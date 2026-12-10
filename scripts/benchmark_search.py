"""Measure local search against a labelled synthetic bank. Never open the user's bank."""
import argparse
import json
import math
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def measure(tool, size, repeats):
    bank = Path(tool.BANK_DIR)
    (bank / "knowledge").mkdir(parents=True)
    (bank / "projects").mkdir()
    (bank / "user").mkdir()
    # Entries include an invalidated version and two confusable project labels.
    fixtures = [
        ("section", "河湖断面排频计算", "knowledge", "active", []),
        ("station", "水文站实时水位查询", "knowledge", "active", []),
        ("current", "泵站调度现行规程", "projects", "active", []),
        ("retired", "泵站调度旧规程", "projects", "invalidated", []),
        ("rare", "观测记录专项安排", "projects", "active", []),
        ("device", "观测设备专属目录", "knowledge", "active",
         ["scope:device", "device:laptop", "project:alpha"]),
        ("foreign", "观测设备专属目录", "knowledge", "active",
         ["scope:device", "device:workstation", "project:alpha-mobile"]),
    ]
    for i in range(size - len(fixtures)):
        fixtures.append((f"filler-{i}", f"观测记录归档 {i}", "user", "active", []))
    for name, title, category, status, tags in fixtures:
        meta = tool._build_meta(title, tags, category, "medium", "benchmark", False, "fact", False)
        meta["status"] = status
        (bank / category / (name + ".md")).write_text(tool.build_frontmatter(meta, title), encoding="utf8")
    tool.rebuild_index(verbose=False)
    positive_cases = [
        ("排频", {}, "section"),
        ("断面怎么做排频", {}, "section"),
        ("请问怎么查到水文站的实时水位", {}, "station"),
        ("泵站调度", {}, "current"),
        ("观测", {"category": "projects"}, "rare"),
        ("观测设备专属目录", {"device": "laptop"}, "device"),
        ("观测设备专属目录", {"tag": "project:alpha"}, "device"),
    ]
    related_but_unsupported = "本月泵站调度的预算由哪位主管审批"
    cases = positive_cases + [("xyzneverfound", {}, None), (related_but_unsupported, {}, None)]
    elapsed, recall, retired_hits, project_hits = [], [], [], []
    negative_errors, related_strong_hits = [], []
    for _ in range(repeats):
        for query, filters, expected in cases:
            start = time.perf_counter()
            hits = tool.search_items(query, limit=5, bump_hits=False, **filters)
            elapsed.append((time.perf_counter() - start) * 1000)
            names = [Path(it["path"]).stem for it in hits]
            if expected is not None:
                recall.append(expected in names)
            elif query == related_but_unsupported:
                related_strong_hits.append(any(it["score"] >= tool.STRONG_MATCH_THRESHOLD for it in hits))
            else:
                negative_errors.append(bool(names))
            if expected == "current":
                retired_hits.append("retired" in names)
            if "tag" in filters:
                project_hits.append(any(name != expected for name in names))
    return {"entries": size, "queries": len(elapsed), "recall_at_5": statistics.mean(recall),
            "retired_version_rate": statistics.mean(retired_hits),
            "negative_false_positive_rate": statistics.mean(negative_errors),
            "related_negative_strong_match_rate": statistics.mean(related_strong_hits),
            "project_filter_leak_rate": statistics.mean(project_hits),
            "p95_ms": round(sorted(elapsed)[math.ceil(.95 * len(elapsed)) - 1], 2),
            "python": platform.python_version(), "sqlite": sqlite3.sqlite_version}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=512)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.size < 7 or args.repeats < 1:
        parser.error("size must be at least 7 and repeats must be positive")
    if args.worker:
        # The parent copies only the code and owns the temporary directory.
        if not Path.cwd().samefile(Path(__file__).resolve().parents[1]) or not (Path.cwd() / ".benchmark").is_file():
            parser.error("worker needs a temporary benchmark directory")
        import memory_tool
        print(json.dumps(measure(memory_tool, args.size, args.repeats)))
        return
    with tempfile.TemporaryDirectory() as tmp:
        scripts = Path(tmp) / "scripts"
        scripts.mkdir()
        for src in Path(__file__).resolve().parent.glob("*.py"):
            shutil.copyfile(src, scripts / src.name)
        (Path(tmp) / ".benchmark").touch()
        subprocess.run([sys.executable, str(scripts / Path(__file__).name), "--worker",
                        "--size", str(args.size), "--repeats", str(args.repeats)], cwd=tmp, check=True)


if __name__ == "__main__":
    main()
