Option Explicit

Dim shell, fso, appDir, batPath, checkOnly, command, exitCode

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = appDir
batPath = fso.BuildPath(appDir, "launch.bat")

If Not fso.FileExists(batPath) Then
    MsgBox "launch.bat not found:" & vbCrLf & batPath, _
           vbCritical, "ChitoseExtract"
    WScript.Quit 1
End If

checkOnly = False
If WScript.Arguments.Count > 0 Then
    checkOnly = (LCase(WScript.Arguments(0)) = "--check")
End If

command = Chr(34) & batPath & Chr(34)
If checkOnly Then command = command & " --check"

' launch.bat detaches the GUI itself. Waiting here only captures launcher errors.
exitCode = shell.Run(command, 0, True)

If exitCode <> 0 And Not checkOnly Then
    MsgBox "Build the GPUI application first:" & vbCrLf & _
           fso.BuildPath(appDir, "prototype-gpui\build.ps1"), _
           vbCritical, "ChitoseExtract"
End If

WScript.Quit exitCode
