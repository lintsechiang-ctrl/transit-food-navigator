Set WshShell = CreateObject("WScript.Shell")
Set FSO = CreateObject("Scripting.FileSystemObject")
strDir = FSO.GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = strDir

strExtra = ""
If WScript.Arguments.Count > 0 Then
    If LCase(WScript.Arguments(0)) = "--scheduled" Then
        strExtra = " -ScheduledCheck"
    End If
End If

strCmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & strDir & "\watchdog.ps1""" & strExtra
WshShell.Run strCmd, 0, False
