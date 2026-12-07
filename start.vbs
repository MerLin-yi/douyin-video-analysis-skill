Set ws = CreateObject("WScript.Shell")
projectDir = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\"))
ws.CurrentDirectory = projectDir
ws.Run Chr(34) & projectDir & "start_server.cmd" & Chr(34), 0, False
