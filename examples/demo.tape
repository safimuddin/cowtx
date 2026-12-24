# VHS tape to render a crisp 30s demo GIF for cowtx v0.3
# Install vhs: brew install vhs
# Render:      vhs examples/demo.tape

Output examples/cowtx_demo.gif
Set Shell "bash"
Set FontSize 14
Set Width 1100
Set Height 520
Set TypingSpeed 40ms

Type "uv run python examples/run_demo.py"
Enter
Sleep 10s
