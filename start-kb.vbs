' ============================================================
'  AkaiRye workbench - silent launcher (no console window)
'  Real logic lives in start-kb.bat
'  Double-click to start; put a COPY of this file (or a shortcut
'  to it) into shell:startup for auto-start. Both work.
'  NOTE: keep this file ASCII-only, non-ASCII comments get
'        misparsed by wscript under the zh-CN code page.
' ============================================================
Option Explicit

Dim sh, fso, root, bat, try, envRoot, i
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

' 1) next to this file - the normal case (run from the project dir)
root = fso.GetParentFolderName(WScript.ScriptFullName)
bat = ""

' 2) AKAI_ROOT environment variable, if the user ever sets one
On Error Resume Next
envRoot = sh.Environment("PROCESS")("AKAI_ROOT")
On Error GoTo 0

' 3) hardcoded project root - the fallback that makes a copy placed
'    in shell:startup still work (the startup folder has no bat).
'    UPDATE THIS LINE when the project moves to another folder/disk.
try = Array( _
  root & "\start-kb.bat", _
  "E:\project\AkaiRye\AkaiRye\start-kb.bat" _
)

For i = 0 To UBound(try)
  If bat = "" Then
    If fso.FileExists(try(i)) Then bat = try(i)
  End If
Next

If bat = "" Then
  If envRoot <> "" Then
    If fso.FileExists(envRoot & "\start-kb.bat") Then bat = envRoot & "\start-kb.bat"
  End If
End If

If bat = "" Then
  MsgBox "Launcher not found." & vbCrLf & vbCrLf & _
         "Looked for start-kb.bat in:" & vbCrLf & _
         "  " & root & vbCrLf & _
         "  E:\project\AkaiRye\AkaiRye" & vbCrLf & vbCrLf & _
         "If the project was moved, edit line ~30 of:" & vbCrLf & _
         "  " & WScript.ScriptFullName, 16, "AkaiRye"
  WScript.Quit 1
End If

' 0 = hidden window, False = do not wait for exit
sh.Run """" & bat & """", 0, False
