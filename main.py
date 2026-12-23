import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main():
    import shutil

    output = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    os.makedirs(output, exist_ok=True)
    shutil.copyfile(os.path.join(os.path.dirname(__file__), "PREDICTED.json"),
                    os.path.join(output, "PREDICTED.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
