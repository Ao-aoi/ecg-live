@echo off
rem kokolog_live.exe をこのPCで作る(GitHub Actionsが使えないとき用)。Python 3.10〜3.12 が必要。
pip install numpy scipy pandas matplotlib japanize-matplotlib packaging bleak pyinstaller || exit /b 1
rem 解析部は非公開リポジトリ ecg_test の 20260901_viewer.py。隣のフォルダ ..\ecg_test にある想定
copy /Y ..\ecg_test\20260901_viewer.py viewer_core.py || exit /b 1
pyinstaller --noconfirm --onefile --windowed --name kokolog_live --icon pc_icon.ico --hidden-import viewer_core --hidden-import live_core --hidden-import live_ble --collect-all bleak --collect-all japanize_matplotlib --collect-submodules winrt --collect-submodules matplotlib.backends live_app.py || exit /b 1
dist\kokolog_live.exe --selftest --selftest-out selftest.txt
type selftest.txt
echo 完成: dist\kokolog_live.exe
