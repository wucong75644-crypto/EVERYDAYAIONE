"""Read one remote rules snapshot and a local, untrusted project index. Never grant authority."""

import argparse
import csv
import io
import os
import re
import stat
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV = "docs/development/"
OVERVIEW = "docs/document/TECH_平台架构与职责边界.md"
SUPERVISOR = [DEV + name + ".md" for name in ("SUPERVISOR", "ROLE_DIRECTORY", "PROJECT_REGISTRY")]
REQUIRED = {
    "顺序",
    "任务编号",
    "阶段",
    "当前状态",
    "直接前置",
    "实际工作树",
    "任务分支",
    "开发基线",
    "发布结果",
    "最终候选SHA",
}
ID = re.compile(r"(?:专项|(?:库|后置|[A-Za-z]+)?[0-9][0-9A-Za-z.-]{0,39})")
SHA = re.compile("[0-9a-f]{40}")
ACTIVE = {"本地核签通过，待阶段集成", "开发中", "在办", "实施中", "进行中", "待复审", "测试中"}
STATUS = ACTIVE | {"待启动", "已验收关闭", "待三阶段完成后启动", "已完成", "待验收", "已暂停"}


def git(*args, tree=ROOT):
    return (
        subprocess.check_output(
            ["git", "-c", "core.fsmonitor=false", *args], cwd=tree, stderr=subprocess.DEVNULL, timeout=30
        )
        .decode("utf-8", "surrogateescape")
        .rstrip("\n")
    )


def facts(tree):
    if Path(git("rev-parse", "--show-toplevel", tree=tree)) != tree:
        raise ValueError
    if tree != ROOT:
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if git(*common, tree=tree) != git(*common):
            raise ValueError
    head = git("rev-parse", "--verify", "HEAD", tree=tree)
    branch = git("branch", "--show-current", tree=tree)
    dirty = bool(git("status", "--porcelain", "--untracked-files=normal", tree=tree))
    label = branch if re.fullmatch(r"[A-Za-z0-9._/-]+", branch) else "分离或需人工核实"
    print(f"branch={label} checkout={head} 状态={'有差异' if dirty else '干净'}")
    return head, branch


def overview_body(text):
    sections = re.split(r"^## 架构总纲$", text, flags=re.M)
    if len(sections) != 2:
        return ""
    return re.split(r"^## ", sections[1], maxsplit=1, flags=re.M)[0].strip()


def rules(full):
    print("当前工作树", end=" ")
    facts(ROOT)
    try:
        ref = git("ls-remote", "--exit-code", "origin", "refs/heads/main")
    except subprocess.SubprocessError:
        ref = ""
    stable, _, name = ref.partition("\t")
    if not SHA.fullmatch(stable) or name != "refs/heads/main":
        print("无法核实远端 main，不使用本地副本替代")
        return False
    print(f"stable_main={stable}")
    complete = True
    for path in ["AGENTS.md", DEV + "COLLABORATION.md", OVERVIEW, *SUPERVISOR]:
        try:
            text = git("cat-file", "blob", f"{stable}:{path}")
        except subprocess.SubprocessError:
            text = ""
        if not text.strip() or (path == OVERVIEW and not overview_body(text)):
            print(f"主线缺失或不可读 {path}")
            complete = False
            continue
        local = ROOT / path
        same = (
            local.is_file()
            and not local.is_symlink()
            and local.resolve() == local
            and local.read_text().rstrip("\n") == text
        )
        print(f"主线可读 {path} 当前树{'一致' if same else '有差异，核对适用范围'}")
        if full and path in SUPERVISOR:
            print(text)
    return complete


def read_local(path, limit):
    # Normalize only the two system aliases used by macOS scratch directories.
    if sys.platform == "darwin" and path.parts[:2] in (("/", "tmp"), ("/", "var")):
        path = Path("/private", *path.parts[1:])
    if not path.is_absolute() or path.resolve() != path or not path.is_file():
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data.decode("utf-8-sig")


def tracker(trees):
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    (location,) = read_local(common / "supervisor-tracker.path", 8192).splitlines()
    path = Path(location)
    if path.suffix.lower() != ".csv" or any(t in path.resolve().parents for t in trees):
        raise ValueError
    reader = csv.DictReader(io.StringIO(read_local(path, 16 * 1024 * 1024), newline=""), strict=True)
    names = reader.fieldnames or []
    if not REQUIRED.issubset(names) or len(set(names)) != len(names):
        raise ValueError
    tasks = {}
    sequences = set()
    for row in reader:
        key = row["任务编号"]
        if (
            None in row
            or None in row.values()
            or key in tasks
            or not ID.fullmatch(key)
            or (row["顺序"] != "专项" and row["顺序"] in sequences)
            or not ID.fullmatch(row["顺序"])
            or not row["当前状态"].strip()
        ):
            raise ValueError
        tasks[key] = row
        sequences.add(row["顺序"])
    if any(r["顺序"] in tasks and r["顺序"] != k for k, r in tasks.items()):
        raise ValueError
    if not tasks:
        raise ValueError
    return tasks


def show_task(row, trees):
    status = row["当前状态"]
    label = status if status in STATUS else "其他状态，查原表"
    print(f"{row['顺序']} {row['任务编号']} {label}")
    if not row["实际工作树"] and not row["任务分支"]:
        print("工作树未登记")
        return status not in ACTIVE
    tree = Path(row["实际工作树"])
    if tree not in trees or not tree.is_dir() or tree.resolve() != tree:
        print("工作树不在本仓有效登记范围，核实历史或清理记录")
        return False
    head, branch = facts(tree)
    if not branch or branch != row["任务分支"]:
        print("任务分支不符")
        return False
    release = re.search(r"本地已提交 ([0-9a-f]{40})(?![0-9a-f])", row["发布结果"])
    labels = [("开发基线", row["开发基线"]), ("最终候选", row["最终候选SHA"])]
    if release:
        labels.append(("本地提交", release[1]))
    for label, sha in labels:
        if not sha and label == "最终候选":
            continue
        if not SHA.fullmatch(sha):
            print(label, "缺完整版本")
            return False
        try:
            git("merge-base", "--is-ancestor", sha, head)
        except subprocess.SubprocessError:
            print(label, "非当前历史或缺对象")
            return False
        print(label, sha, "同 HEAD" if sha == head else "是 HEAD 祖先，复核后续差异")
    if head != row["开发基线"] and "未提交" in row["发布结果"]:
        print("发布列登记未提交，当前 HEAD 已超出基线，待复核本卡归属")
        return False
    return True


def progress(task):
    # Never run Git at a path supplied by the tracker unless registered in this repository.
    trees = {
        Path(record.split("\0", 1)[0][9:])
        for record in git("worktree", "list", "--porcelain", "-z").split("\0\0")
        if record.startswith("worktree ")
    }
    tasks = tracker(trees)
    print(f"跟踪表已定位，共 {len(tasks)} 项。状态来自登记，不推断下一卡。")
    if task is None:
        counts = Counter(r["当前状态"] if r["当前状态"] in STATUS else "其他状态" for r in tasks.values())
        for status, count in counts.items():
            print(status, count)
        active = {}
        for row in tasks.values():
            if row["当前状态"] in ACTIVE:
                print(row["顺序"], row["任务编号"], row["当前状态"])
                active[(row["实际工作树"], row["任务分支"])] = row
        print("各在办或待集成工作树的表内末项，按 --task 单查前置")
        return all([show_task(row, trees) for row in active.values()])
    matches = [r for r in tasks.values() if task in (r["顺序"], r["任务编号"])]
    if len(matches) != 1:
        print("任务缺失或标识不唯一")
        return False
    row = matches[0]
    complete = show_task(row, trees)
    for key in row["直接前置"].split("、"):
        if key not in tasks or key == row["任务编号"]:
            print("直接前置未关联唯一任务，人工查原卡")
            complete = False
        else:
            print("直接前置", end=" ")
            complete &= show_task(tasks[key], trees)
    return complete


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("mode", choices=["supervisor", "supervisor-check"])
    parser.add_argument("--task", action="append")
    args = parser.parse_args()
    if args.task and (len(args.task) != 1 or not ID.fullmatch(args.task[0])):
        parser.error("--task 只接受一个顺序或任务编号")
    os.environ.update(
        GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0"
    )
    verified = rules(args.mode == "supervisor")
    try:
        verified &= progress(args.task[0] if args.task else None)
    except (OSError, RuntimeError, ValueError, csv.Error, subprocess.SubprocessError):
        print("跟踪定位、表结构或工作树核查存在缺口，查 PROJECT_REGISTRY.md")
        verified = False
    print(
        "人工待核：实际阅读与版本差异、任次与在途写入、授权和停止点、前置及证据、"
        "主开发、行业对照、文档、独测、独审和主管回避。命令不派工、不授权、不核签。"
    )
    if not verified:
        print("存在缺口，暂停受影响的派工与开发。")
    return 0 if verified else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("无法核实仓库或规则，暂停受影响的派工与开发。")
