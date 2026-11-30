' ============================================================
'  AkaiRye 售后工作台 —— 静默启动（不弹控制台窗口）
'  实际逻辑在 start-kb.bat，语言固定为英文以免编码问题
'  双击本文件即启动；开机自启是指向本文件的快捷方式
' ============================================================
Option Explicit

Dim sh, fso, root, bat
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

root = fso.GetParentFolderName(WScript.ScriptFullName)
bat = root & "\start-kb.bat"

If Not fso.FileExists(bat) Then
  MsgBox "Launcher not found: " & bat, 16, "AkaiRye"
  WScript.Quit 1
End If

' 0 = hidden window, False = do not wait for exit
sh.Run """" & bat & """", 0, False
