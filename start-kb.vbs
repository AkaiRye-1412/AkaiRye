' ============================================================
'  AkaiRye 售后工作台 —— 静默启动（不弹控制台窗口）
'  实际逻辑在 start-kb.bat，语言固定为英文以免编码问题
'  双击本文件即启动；放进 shell:startup 即开机自启
'  （复制本文件本身、或放它的快捷方式，两种都可用）
' ============================================================
Option Explicit

Dim sh, fso, root, bat
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

root = fso.GetParentFolderName(WScript.ScriptFullName)
bat = root & "\start-kb.bat"

' 同目录找不到 start-kb.bat 时，回退到项目绝对路径。
' 用途：本文件被直接复制进 shell:startup 后，同目录里没有 bat，
' 靠这一行仍能启动，不必另建快捷方式。
' 项目搬家（改名/换盘）后，需同步改这里的路径，否则会报找不到启动脚本。
If Not fso.FileExists(bat) Then
  bat = "E:\项目开发\AkaiRye\AkaiRye\start-kb.bat"
End If

If Not fso.FileExists(bat) Then
  MsgBox "Launcher not found: " & bat, 16, "AkaiRye"
  WScript.Quit 1
End If

' 0 = hidden window, False = do not wait for exit
sh.Run """" & bat & """", 0, False
