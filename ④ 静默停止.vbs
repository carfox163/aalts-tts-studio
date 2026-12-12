' CreativeLearner TTS 配音坊 - 静默停止（无黑框）
Set ws = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = "pythonw.exe"
scr = dir & "\launcher.py"
If Not fso.FileExists(scr) Then
  MsgBox "缺少 launcher.py，请检查安装是否完整。", 16, "停止失败"
  WScript.Quit 1
End If
ws.Run """" & pyw & """ """ & scr & """ stop", 0, False
