' Start mrec in the background without a console window.
Option Explicit

Dim shell, fso, root, pythonExe, command, arg
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

root = fso.GetParentFolderName(WScript.ScriptFullName)
pythonExe = fso.BuildPath(root, ".venv\Scripts\python.exe")

If Not fso.FileExists(pythonExe) Then
  MsgBox "Python virtual environment not found. Follow README.md to set up mrec first.", vbExclamation, "mrec"
  WScript.Quit 1
End If

command = """" & pythonExe & """ -m mrec"
For Each arg In WScript.Arguments
  command = command & " " & arg
Next

shell.CurrentDirectory = root
shell.Run command, 0, False
