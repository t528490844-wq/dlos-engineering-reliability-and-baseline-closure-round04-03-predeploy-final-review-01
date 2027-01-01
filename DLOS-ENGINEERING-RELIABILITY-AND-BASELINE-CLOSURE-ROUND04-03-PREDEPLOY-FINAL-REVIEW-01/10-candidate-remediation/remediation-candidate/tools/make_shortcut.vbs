Option Explicit
Dim ws, s, desk, lnkPath
Set ws = CreateObject("WScript.Shell")
desk = ws.SpecialFolders("Desktop")
lnkPath = desk & "\Jarvis.lnk"
Set s = ws.CreateShortcut(lnkPath)
s.TargetPath = "C:\Users\SHAONVDEMENG\.workbuddy-ai\binaries\python\versions\3.13.12\pythonw.exe"
s.Arguments = """C:\Users\SHAONVDEMENG\Desktop\Jarvis\launch.pyw"""
s.WorkingDirectory = "C:\Users\SHAONVDEMENG\Desktop\Jarvis"
s.IconLocation = "C:\Users\SHAONVDEMENG\Desktop\Jarvis\assets\jarvis.ico,0"
s.Description = "Jarvis - Local Butler"
s.WindowStyle = 1
s.Save

Dim c
Set c = ws.CreateShortcut(lnkPath)
WScript.Echo "path      : " & lnkPath
WScript.Echo "target    : " & c.TargetPath
WScript.Echo "arguments : " & c.Arguments
WScript.Echo "workdir   : " & c.WorkingDirectory
WScript.Echo "icon      : " & c.IconLocation
WScript.Echo "desc      : " & c.Description
