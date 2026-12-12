' CreativeLearner TTS ≈‰“Ù∑ª - Œﬁ∫⁄øÚ∆Ù∂Ø£®±æµÿ≤÷ø‚∞Ê£©
Set ws = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = "pythonw.exe"
scr = dir & "\launcher.py"
If Not fso.FileExists(scr) Then
  MsgBox "»±…Ÿ launcher.py°£", 16, "∆Ù∂Ø ß∞‹"
  WScript.Quit 1
End If
ws.Run """" & pyw & """ """ & scr & """", 0, False
