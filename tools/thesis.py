"""Build the thesis or package its sources for Overleaf using Python 3."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "thesis"
OUTPUT = ROOT / "build"


def build():
    engine = shutil.which("xelatex")
    if engine is None:
        raise SystemExit("找不到 xelatex。请安装 TeX Live 2026 完整版并把它的 bin 目录加入 PATH。")
    working = OUTPUT / "latex"
    working.mkdir(parents=True, exist_ok=True)
    command = [engine, "-interaction=nonstopmode", "-halt-on-error", "-file-line-error",
               f"-output-directory={working}", "thesis.tex"]
    for run in range(1, 6):
        log = working / f"pass-{run}.log"
        print(f"XeLaTeX 第 {run} 轮", flush=True)
        with log.open("wb") as stream:
            result = subprocess.run(command, cwd=SOURCE, stdout=stream, stderr=subprocess.STDOUT)
        if result.returncode:
            raise SystemExit(f"编译失败。请查看 {log}")
        transcript = (working / "thesis.log").read_text(encoding="utf-8", errors="replace")
        rerun = any(text in transcript for text in
                    ("Rerun to get", "rerun LaTeX", "There were undefined references",
                     "There were undefined citations"))
        if run >= 3 and not rerun:
            print(working / "thesis.pdf")
            return
    raise SystemExit(f"交叉引用在 5 轮编译后仍未稳定，请检查 {working / 'thesis.log'}")


def pack():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    archive = OUTPUT / "大论文_Overleaf.zip"
    root_files = {"latexmkrc", "使用说明.txt"}
    source_formats = {".tex", ".cls", ".sty", ".cfg", ".bib", ".bst"}
    figure_formats = {".pdf", ".png", ".jpg", ".jpeg", ".eps"}
    with ZipFile(archive, "w") as bundle:
        for path in sorted(SOURCE.rglob("*")):
            relative = path.relative_to(SOURCE)
            if not path.is_file() or any(part.startswith(".") for part in relative.parts):
                continue
            top = relative.parts[0]
            include = (path.name in root_files and len(relative.parts) == 1
                       or path.suffix.lower() in source_formats
                       or top == "figures" and path.suffix.lower() in figure_formats)
            if include:
                entry = ZipInfo(relative.as_posix(), (1980, 1, 1, 0, 0, 0))
                entry.compress_type = ZIP_DEFLATED
                entry.external_attr = 0o100644 << 16
                bundle.writestr(entry, path.read_bytes())
    print(archive)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "pack"))
    args = parser.parse_args()
    if args.action == "build":
        build()
    else:
        pack()
