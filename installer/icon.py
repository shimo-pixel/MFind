"""Keep the supplied Windows icon and all its original resolutions intact."""
from pathlib import Path
from shutil import copyfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "front" / "Find-Peek-Small.ico"
TARGET = ROOT / "find_app" / "MFind.ico"


def main():
    copyfile(SOURCE, TARGET)


if __name__ == "__main__":
    main()
