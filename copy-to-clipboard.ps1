# copy-to-clipboard.ps1 - 简化版
# 提取目录结构和代码内容到剪贴板

# 定义要排除的文件夹和文件后缀
$excludeDirs = @('.git', 'node_modules', '__pycache__', 'venv', '.venv', 'dist', 'build')
$excludeExtensions = @('.exe', '.dll', '.so', '.png', '.jpg', '.jpeg', '.gif', '.mp4', '.zip', '.tar', '.gz', '.jar', '.class', '.pyc')
$maxFileSize = 100KB

# 先输出目录结构
$treeOutput = tree /F /A
$clipboardContent = "===== 目录结构 =====`n$treeOutput`n`n===== 文件内容 ====="

# 遍历并读取文件内容
Get-ChildItem -Recurse -File | ForEach-Object {
    $file = $_
    $relativePath = $file.FullName.Substring((Get-Location).Path.Length + 1)
    
    # 排除检查
    $isExcluded = $false
    foreach ($dir in $excludeDirs) {
        if ($file.FullName -like "*\$dir\*") { $isExcluded = $true; break }
    }
    if ($isExcluded) { return }
    if ($excludeExtensions -contains $file.Extension.ToLower()) { return }
    if ($file.Length -gt $maxFileSize) { return }

    # 添加文件头和内容
    $fileContent = Get-Content $file.FullName -Raw -ErrorAction SilentlyContinue
    $clipboardContent += "`n`n----- FILE: $relativePath -----`n$fileContent"
}

# 复制到剪贴板
$clipboardContent | Set-Clipboard

# 输出状态信息
Write-Host "✅ 提取完成！目录结构和代码已复制到剪贴板" -ForegroundColor Green
Write-Host "现在你可以直接去对话框按 Ctrl+V 粘贴了。" -ForegroundColor Cyan
