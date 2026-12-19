Set fso = CreateObject("Scripting.FileSystemObject")
Set shellApp = CreateObject("Shell.Application")
Set WshShell = CreateObject("WScript.Shell")

currentDir = fso.GetParentFolderName(WScript.ScriptFullName)
WshShell.Environment("Process")("PYTHONDONTWRITEBYTECODE") = "1"

scriptPath = fso.BuildPath(currentDir, "core\main.py")
If Not fso.FileExists(scriptPath) Then
    MsgBox "No se encontro core\main.py." & vbCrLf & _
           "Asegurate de descomprimir el paquete completo antes de ejecutar.", vbCritical, "JOSFER PRO"
    WScript.Quit 1
End If

pythonwPath = fso.BuildPath(currentDir, "python_runtime\pythonw.exe")
pythonPath = fso.BuildPath(currentDir, "python_runtime\python.exe")
args = "-B " & Chr(34) & scriptPath & Chr(34)

If fso.FileExists(pythonwPath) Then
    shellApp.ShellExecute pythonwPath, args, currentDir, "open", 0
ElseIf fso.FileExists(pythonPath) Then
    shellApp.ShellExecute pythonPath, args, currentDir, "open", 0
Else
    MsgBox "No se encontro el entorno portatil de Python en python_runtime." & vbCrLf & _
           "Si usas Python del sistema, ejecuta Iniciar.bat.", vbCritical, "JOSFER PRO"
    WScript.Quit 1
End If
