' Starts TAK Video Restreamer in the background (tray icon only, no console window).
' Used by the "TAK Video Restreamer" shortcut and by start.bat.
' A second launch while it is already running just opens the web page.
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
args = ""
For Each a In WScript.Arguments
    args = args & " " & a
Next
CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & root & "\tray.ps1""" & args, 0, False
