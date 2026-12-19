Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
currentDir = fso.GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = currentDir

pythonwPath = currentDir & "\python_runtime\pythonw.exe"
pythonPath = currentDir & "\python_runtime\python.exe"
scriptPath = currentDir & "\core\main.py"

If fso.FileExists(pythonwPath) Then
    WshShell.Run Chr(34) & pythonwPath & Chr(34) & " -B " & Chr(34) & scriptPath & Chr(34), 0, False
ElseIf fso.FileExists(pythonPath) Then
    WshShell.Run Chr(34) & pythonPath & Chr(34) & " -B " & Chr(34) & scriptPath & Chr(34), 0, False
Else
    MsgBox "No se encontro el entorno portatil de Python en python_runtime." & vbCrLf & _
           "Asegurate de descomprimir el paquete completo antes de ejecutar.", vbCritical, "JOSFER PRO"
End If
