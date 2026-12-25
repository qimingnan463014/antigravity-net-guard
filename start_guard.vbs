Option Explicit
Dim fso, shell, scriptDir, pythonwPath, appPath, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
appPath = fso.BuildPath(scriptDir, "tray_app.py")
pythonwPath = "pythonw.exe"

shell.CurrentDirectory = scriptDir
cmd = """" & pythonwPath & """ """ & appPath & """"
shell.Run cmd, 0, False
