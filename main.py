"""启动入口：python main.py [配置路径]"""

import sys
from pathlib import Path

from scope.app import main

if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.argv[1] = str(Path(sys.argv[1]).expanduser())
    else:
        sys.argv.append(str(Path(__file__).parent / "config.json"))

    main()
