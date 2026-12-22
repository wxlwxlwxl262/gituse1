"""启动入口：python main.py [配置路径]"""

import sys
from pathlib import Path

from scope.console import main

if __name__ == "__main__":
    if getattr(sys, 'frozen', False):
        # 打包后：以 exe 所在目录为基准
        base_dir = Path(sys.executable).parent
    else:
        # 开发环境：以脚本所在目录为基准
        base_dir = Path(__file__).parent

    if len(sys.argv) > 1:
        sys.argv[1] = str(Path(sys.argv[1]).expanduser())
    else:
        sys.argv.append(str(base_dir / "config.json"))

    main()


# if __name__ == "__main__":
#     if len(sys.argv) > 1:
#         sys.argv[1] = str(Path(sys.argv[1]).expanduser())
#     else:
#         sys.argv.append(str(Path(__file__).parent / "config.json"))
#     main()


