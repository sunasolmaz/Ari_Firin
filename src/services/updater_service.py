# src/services/updater_service.py
"""
Arı Fırın - Otomatik Güncelleme ve Canlılık (Heartbeat) Servisi
Raspberry Pi üzerindeki Merkezi Sunucu ile konuşur.
İnternet kesildiğinde veya sunucuya ulaşılamadığında uygulamanın çalışmasını engellemez.
"""

import os
import sys
import json
import re
import tempfile
import threading
import subprocess
import requests
from typing import Optional, Dict
from urllib.parse import urlparse

from PyQt5.QtWidgets import QMessageBox, QProgressDialog, QApplication
from PyQt5.QtCore import Qt, QTimer, QObject, pyqtSignal

from ..core.config import config
from ..core.logger import logger
from ..core.version import APP_VERSION, get_version


def parse_version(v_str: str) -> tuple:
    """Sürüm stringini sayı demetine dönüştürür (örn: '1.0.5' -> (1, 0, 5))"""
    try:
        clean = v_str.strip().lstrip("v")
        parts = tuple(int(x) for x in clean.split(".") if x.isdigit())
        return parts if parts else (0, 0, 0)
    except Exception:
        return (0, 0, 0)


class UpdaterBridge(QObject):
    """Thread'ler arası Qt sinyal köprüsü (GUI Thread'e güvenli bildirim için)"""
    update_found = pyqtSignal(str, str, str, bool)
    up_to_date = pyqtSignal()
    download_progress = pyqtSignal(int)
    download_finished = pyqtSignal(str)
    download_failed = pyqtSignal(str)


class UpdaterService:
    """Merkezi sunucu ile versiyon kontrolü ve canlılık takibi"""

    def __init__(self):
        self.project_id = config.get("update.project_id", "ari_firin")
        self.server_url = config.get("update.server_url", "http://sunaos:8000").rstrip("/")
        self.enabled = config.get("update.enabled", True)
        self.current_version = APP_VERSION
        self.license_key = config.get("update.license_key", "ARI-FIRIN-TEKIRDAG-2026")

        self.bridge = UpdaterBridge()
        self.bridge.update_found.connect(self._on_update_found)
        self.bridge.up_to_date.connect(self._on_up_to_date)
        self.bridge.download_finished.connect(self._launch_installer_and_exit)
        self.bridge.download_failed.connect(self._on_download_failed)

        self._heartbeat_timer: Optional[QTimer] = None
        self._update_check_timer: Optional[QTimer] = None
        self._progress_dialog: Optional[QProgressDialog] = None
        self.latest_update_info: Optional[Dict] = None

    def start_background_services(self):
        """Arka plan servislerini başlatır"""
        if not self.enabled:
            return

        logger.info(f"🌐 Güncelleyici servisi başlatıldı (Sunucu: {self.server_url}, Mevcut: v{self.current_version})")

        # 1. Açılışta güncelleme kontrolü (1.5 saniye sonra)
        QTimer.singleShot(1500, lambda: self.check_for_updates(silent=True))

        # 2. Periyodik güncelleme kontrolü (Her 15 dakikada bir)
        self._update_check_timer = QTimer()
        self._update_check_timer.timeout.connect(lambda: self.check_for_updates(silent=True))
        self._update_check_timer.start(15 * 60 * 1000)

        # 3. Kalp atışı (Her 10 dakikada bir)
        self._heartbeat_timer = QTimer()
        self._heartbeat_timer.timeout.connect(self._send_heartbeat_async)
        self._heartbeat_timer.start(10 * 60 * 1000)

        # İlk kalp atışını hemen gönder
        self._send_heartbeat_async()

    def check_for_updates(self, silent=True):
        """Sunucudaki yeni sürümü arka plan iş parçacığında kontrol eder"""
        def _worker():
            try:
                # Güncel sürümü dinamik olarak yeniden oku
                self.current_version = get_version()

                latest_ver = None
                download_url = None
                notes = "Hata düzeltmeleri ve performans iyileştirmeleri."
                force = False

                # 1. Öncelikli olarak port 8001 statik güncelleme sunucusunu kontrol et (version.txt)
                cfg_url = config.get("update.url", "").strip()
                static_url = cfg_url
                if not static_url or ":8001" not in static_url:
                    host = urlparse(static_url or self.server_url).hostname
                    if host:
                        static_url = f"http://{host}:8001/version.txt"

                if static_url:
                    try:
                        r = requests.get(static_url, timeout=5)
                        if r.status_code == 200:
                            cand_ver = r.text.strip()
                            if cand_ver and not cand_ver.startswith("{") and any(c.isdigit() for c in cand_ver):
                                latest_ver = cand_ver
                                raw_dl = config.get("update.download_url", "").strip()
                                if raw_dl and ":8001" in raw_dl and re.search(r'v\d+\.\d+\.\d+', raw_dl):
                                    download_url = re.sub(r'v\d+\.\d+\.\d+', f'v{latest_ver}', raw_dl)
                                else:
                                    base_url = static_url.rsplit('/', 1)[0]
                                    download_url = f"{base_url}/AriFirin_v{latest_ver}.zip"
                    except Exception as static_err:
                        logger.debug(f"8001 sürüm sunucusuna ulaşılamadı, merkezi API deneniyor: {static_err}")

                # 2. Eğer 8001'den alınamadıysa merkezi REST API endpoint'ini sorgula (:8000)
                if not latest_ver:
                    api_url = f"{self.server_url}/api/v1/projects/{self.project_id}/version"
                    try:
                        r = requests.get(api_url, timeout=5)
                        if r.status_code == 200:
                            data = r.json()
                            latest_ver = str(data.get("latest_version", "")).strip()
                            raw_dl = data.get("download_url", "")
                            if raw_dl.startswith("http"):
                                download_url = raw_dl
                            else:
                                download_url = f"{self.server_url}{raw_dl}"
                            notes = data.get("release_notes", notes)
                            force = bool(data.get("force_update", False))
                    except Exception as api_err:
                        logger.debug(f"Merkezi API'den sürüm çekilemedi, alternatif deneniyor: {api_err}")

                # 3. Hâlâ alınamadıysa config.json içindeki özel url alanına bak
                if not latest_ver and cfg_url and cfg_url != static_url:
                    r = requests.get(cfg_url, timeout=5)
                    if r.status_code == 200:
                        latest_ver = r.text.strip()
                        download_url = config.get("update.download_url", "")
                        if download_url and re.search(r'v\d+\.\d+\.\d+', download_url):
                            download_url = re.sub(r'v\d+\.\d+\.\d+', f'v{latest_ver}', download_url)
                        elif not download_url:
                            base_url = cfg_url.rsplit('/', 1)[0]
                            download_url = f"{base_url}/AriFirin_v{latest_ver}.zip"

                if not latest_ver:
                    logger.warning("⚠️ Sunucudan sürüm bilgisi alınamadı.")
                    if not silent:
                        self.bridge.download_failed.emit("Sunucudan sürüm bilgisi alınamadı.")
                    return

                logger.info(f"🔍 Sunucu sürüm kontrolü: Sunucu=v{latest_ver}, Mevcut=v{self.current_version}")

                if parse_version(latest_ver) > parse_version(self.current_version):
                    self.latest_update_info = {
                        "version": latest_ver,
                        "download_url": download_url,
                        "notes": notes,
                        "force": force
                    }
                    self.bridge.update_found.emit(latest_ver, download_url, notes, force)
                else:
                    logger.info(f"✅ Uygulama zaten güncel (Mevcut: v{self.current_version}, Sunucu: v{latest_ver})")
                    if not silent:
                        self.bridge.up_to_date.emit()
            except Exception as e:
                logger.warning(f"⚠️ Güncelleme kontrolü yapılamadı: {e}")
                if not silent:
                    self.bridge.download_failed.emit(f"Sunucuya bağlanılamadı:\n{e}")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_update_found(self, latest_ver: str, download_url: str, notes: str, force: bool):
        """Ana GUI thread'inde çalışan güncelleme onay kutusu"""
        self.latest_update_info = {
            "version": latest_ver,
            "download_url": download_url,
            "notes": notes,
            "force": force
        }

        active_win = QApplication.activeWindow()
        msg = (
            f"🚀 Arı Fırın için yeni bir güncelleme mevcut!\n\n"
            f"Mevcut Sürüm: v{self.current_version}\n"
            f"Yeni Sürüm: v{latest_ver}\n\n"
            f"Yenilikler / Değişiklikler:\n{notes or 'Hata düzeltmeleri ve performans iyileştirmeleri.'}\n\n"
            f"Güncellemeyi şimdi indirip kurmak istiyor musunuz?"
        )

        msg_box = QMessageBox(active_win)
        msg_box.setWindowTitle("🚀 Yeni Güncelleme Mevcut")
        msg_box.setText(msg)
        msg_box.setIcon(QMessageBox.Information)
        msg_box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        msg_box.setDefaultButton(QMessageBox.Yes)
        msg_box.setWindowFlags(msg_box.windowFlags() | Qt.WindowStaysOnTopHint)
        msg_box.show()
        msg_box.raise_()
        msg_box.activateWindow()

        reply = msg_box.exec_()

        if reply == QMessageBox.Yes:
            if not download_url:
                QMessageBox.information(
                    active_win, "Bilgi",
                    f"Yeni sürüm (v{latest_ver}) sunucuda tanımlanmış ancak henüz setup dosyası yüklenmemiş."
                )
                return
            self._download_and_install(download_url, latest_ver)
        else:
            if force:
                QMessageBox.critical(
                    active_win, "Zorunlu Güncelleme",
                    "Bu güncelleme zorunludur. Güncelleme yapılmadan uygulama başlatılamaz."
                )
                QApplication.quit()
                import time; time.sleep(0.5); os._exit(0)

    def _on_up_to_date(self):
        active_win = QApplication.activeWindow()
        QMessageBox.information(
            active_win, "Güncelleme Kontrolü",
            f"Uygulamanız zaten güncel!\nKullanılan sürüm: v{self.current_version}"
        )

    def start_download(self, download_url: str, version: str):
        """Public API: Kullanıcı arayüzünden çağrılabilir indirme başlatıcı."""
        return self._download_and_install(download_url, version)

    def _is_trusted_download_url(self, download_url: str) -> bool:
        """İndirme adresinin yalnızca güvenilir güncelleme sunucusuna ait olduğunu doğrular."""
        try:
            parsed = urlparse(download_url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return False
            allowed_hosts = set()
            for cfg_url in (
                self.server_url,
                config.get("update.url", ""),
                config.get("update.download_url", ""),
                config.get("update.cloud_hub_url", ""),
            ):
                if cfg_url:
                    h = urlparse(cfg_url).hostname
                    if h:
                        allowed_hosts.add(h.lower())
            return parsed.hostname.lower() in allowed_hosts
        except Exception:
            return False

    def _download_and_install(self, download_url: str, new_version: str):
        """Kurulum dosyasını indirir"""
        if not download_url.startswith("http"):
            download_url = f"{self.server_url}/{download_url.lstrip('/')}"

        if not self._is_trusted_download_url(download_url):
            logger.warning(f"🚨 Güvensiz güncelleme indirme URL'si engellendi: {download_url}")
            self.bridge.download_failed.emit("Güvenlik ihlali: Güncelleme adresi tanımlı sunucu ile eşleşmiyor!")
            return

        temp_dir = os.path.abspath(tempfile.gettempdir())
        safe_version = re.sub(r'[^0-9A-Za-z._-]', '', str(new_version)).strip(".") or "latest"
        ext = ".zip" if ".zip" in download_url.lower() else ".exe"
        installer_path = os.path.abspath(os.path.join(temp_dir, f"Ari_Firin_Update_v{safe_version}{ext}"))
        if not installer_path.startswith(temp_dir + os.sep):
            self.bridge.download_failed.emit("Geçersiz indirme dosya yolu!")
            return

        active_win = QApplication.activeWindow()
        self._progress_dialog = QProgressDialog(
            "Yeni sürüm indiriliyor, lütfen bekleyin...", "İptal", 0, 100, active_win
        )
        self._progress_dialog.setWindowTitle("İndiriliyor")
        self._progress_dialog.setWindowModality(Qt.ApplicationModal)
        self._progress_dialog.setWindowFlags(self._progress_dialog.windowFlags() | Qt.WindowStaysOnTopHint)
        self._progress_dialog.setAutoClose(True)
        self.bridge.download_progress.connect(self._progress_dialog.setValue)
        self._progress_dialog.show()

        def _download_worker():
            try:
                with requests.get(download_url, stream=True, timeout=120) as r:
                    r.raise_for_status()
                    total_size = int(r.headers.get("content-length", 0))
                    downloaded = 0

                    with open(installer_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=8192):
                            if self._progress_dialog and self._progress_dialog.wasCanceled():
                                return
                            if chunk:
                                f.write(chunk)
                                downloaded += len(chunk)
                                if total_size > 0:
                                    pct = int((downloaded / total_size) * 100)
                                    self.bridge.download_progress.emit(pct)

                self.bridge.download_finished.emit(installer_path)
            except Exception as e:
                self.bridge.download_failed.emit(str(e))

        threading.Thread(target=_download_worker, daemon=True).start()

    def _on_download_failed(self, error_msg: str):
        active_win = QApplication.activeWindow()
        QMessageBox.critical(active_win, "İndirme Hatası", f"Güncelleme dosyası indirilemedi:\n{error_msg}")

    def _launch_installer_and_exit(self, installer_path: str):
        """İndirilen kurulum dosyasını başlatıp mevcut uygulamayı sonlandırır"""
        active_win = QApplication.activeWindow()
        try:
            logger.info(f"Yeni kurulum paketi indirildi: {installer_path}")

            is_real_exe = False
            is_zip_file = False
            if os.path.exists(installer_path) and os.path.getsize(installer_path) > 100:
                try:
                    with open(installer_path, "rb") as f:
                        magic = f.read(4)
                        if magic[:2] == b"MZ":
                            is_real_exe = True
                        elif magic == b"PK\x03\x04":
                            is_zip_file = True
                except Exception:
                    pass

            # ZIP ise çıkar
            if is_zip_file:
                import zipfile
                import shutil
                extract_dir = os.path.join(tempfile.gettempdir(), "ari_firin_update_extracted")
                if os.path.exists(extract_dir):
                    shutil.rmtree(extract_dir, ignore_errors=True)
                os.makedirs(extract_dir, exist_ok=True)
                try:
                    with zipfile.ZipFile(installer_path, 'r') as zip_ref:
                        # Zip Slip (Path Traversal) Güvenlik Doğrulaması
                        abs_extract_dir = os.path.abspath(extract_dir)
                        for member in zip_ref.namelist():
                            target_path = os.path.abspath(os.path.join(extract_dir, member))
                            if not target_path.startswith(abs_extract_dir + os.sep) and target_path != abs_extract_dir:
                                raise ValueError(f"Güvenlik İhlali: ZIP dosyasında yetkisiz dizine taşma tespit edildi: {member}")
                        zip_ref.extractall(extract_dir)

                    extracted_exe = None
                    for root, dirs, files in os.walk(extract_dir):
                        for file in files:
                            if file.lower().endswith(".exe"):
                                extracted_exe = os.path.join(root, file)
                                break
                        if extracted_exe:
                            break

                    if extracted_exe:
                        installer_path = extracted_exe
                        is_real_exe = True
                    else:
                        QMessageBox.warning(active_win, "Hata", "ZIP dosyası indirildi ama içinde .exe bulunamadı!")
                        return
                except Exception as e:
                    QMessageBox.warning(active_win, "Hata", f"ZIP arşivi çıkarılamadı:\n{e}")
                    return

            if is_real_exe:
                QMessageBox.information(
                    active_win, "İndirme Tamamlandı",
                    f"Yeni sürüm başarıyla indirildi!\n"
                    f"Uygulama şimdi kapanacak ve güncelleme otomatik olarak uygulanacak.\n\n"
                    f"Tamam'a bastıktan sonra lütfen bekleyin (5-10 saniye).\n"
                    f"Uygulama otomatik olarak yeniden başlayacak.",
                    QMessageBox.Ok
                )

                current_exe = sys.executable
                if current_exe.lower().endswith("python.exe") or current_exe.lower().endswith("pythonw.exe"):
                    os.startfile(installer_path)
                    QApplication.quit()
                    import time; time.sleep(0.5); os._exit(0)
                    return

                new_exe_dir = os.path.dirname(installer_path)
                current_exe_dir = os.path.dirname(current_exe)

                # Hedef dizindeki config.json, _internal/config.json, .env ve version.txt surum bilgisini guncelle
                new_ver = self.latest_update_info.get("version", "") if self.latest_update_info else ""
                if new_ver:
                    # 1. config.json dosyalarini guncelle (hem ana dizin hem _internal hem de indirilen paket)
                    cfg_targets = [
                        os.path.join(current_exe_dir, "config.json"),
                        os.path.join(current_exe_dir, "_internal", "config.json"),
                        os.path.join(new_exe_dir, "_internal", "config.json"),
                    ]
                    for target_cfg in cfg_targets:
                        if os.path.exists(target_cfg):
                            try:
                                with open(target_cfg, "r", encoding="utf-8-sig") as f:
                                    cdata = json.load(f)
                                cdata.setdefault("application", {})["version"] = new_ver
                                if "update" in cdata and "download_url" in cdata["update"]:
                                    cdata["update"]["download_url"] = re.sub(r'v\d+\.\d+\.\d+', f'v{new_ver}', cdata["update"]["download_url"])
                                with open(target_cfg, "w", encoding="utf-8") as f:
                                    json.dump(cdata, f, indent=4, ensure_ascii=False)
                            except Exception as ce:
                                logger.warning(f"config.json guncellenemedi ({target_cfg}): {ce}")

                    # 2. .env dosyasini guncelle
                    env_targets = [
                        os.path.join(current_exe_dir, ".env"),
                        os.path.join(new_exe_dir, ".env"),
                    ]
                    for target_env in env_targets:
                        if os.path.exists(target_env):
                            try:
                                lines = []
                                with open(target_env, "r", encoding="utf-8") as f:
                                    for line in f:
                                        if line.strip().startswith("APP_VERSION"):
                                            lines.append(f"APP_VERSION={new_ver}\n")
                                        else:
                                            lines.append(line)
                                with open(target_env, "w", encoding="utf-8") as f:
                                    f.writelines(lines)
                            except Exception as ee:
                                logger.warning(f".env guncellenemedi ({target_env}): {ee}")

                    # 3. version.txt dosyasini yaz (hem ana dizin hem paket)
                    for v_dir in [current_exe_dir, new_exe_dir]:
                        try:
                            v_file = os.path.join(v_dir, "version.txt")
                            with open(v_file, "w", encoding="utf-8") as f:
                                f.write(new_ver.strip())
                        except Exception as ve:
                            logger.warning(f"version.txt yazilamadi: {ve}")

                for p_chk in (installer_path, new_exe_dir, current_exe, current_exe_dir):
                    if any(ch in str(p_chk) for ch in ('"', '\n', '\r', '&', '|', '^', '>','<')):
                        raise ValueError("Güvenlik ihlali: Güncelleme dosya yolunda geçersiz karakter tespit edildi.")

                bat_path = os.path.join(tempfile.gettempdir(), "ari_firin_updater.bat")
                log_path = os.path.join(tempfile.gettempdir(), "ari_firin_update.log")

                bat_content = f"""@echo off
chcp 65001 >nul
echo Guncelleme uygulaniyor, lutfen bekleyin... > "{log_path}"
echo. >> "{log_path}"

set "TEMP_EXE={installer_path}"
set "TEMP_DIR={new_exe_dir}"
set "TARGET_EXE={current_exe}"
set "TARGET_DIR={current_exe_dir}"

echo Bekleniyor: Eski uygulama kapanana kadar... >> "{log_path}"

timeout /t 2 /nobreak >nul 2>&1
taskkill /F /T /IM "{os.path.basename(current_exe)}" >nul 2>&1
timeout /t 1 /nobreak >nul 2>&1

echo Uygulama kapandi, dosyalar kopyalaniyor... >> "{log_path}"

if exist "{current_exe_dir}\\_internal" (
    if exist "{current_exe_dir}\\_internal_old" rmdir /S /Q "{current_exe_dir}\\_internal_old" >nul 2>&1
    move /Y "{current_exe_dir}\\_internal" "{current_exe_dir}\\_internal_old" >nul 2>&1
)

robocopy "{new_exe_dir}" "{current_exe_dir}" /E /NP /R:2 /W:1 >> "{log_path}" 2>&1
if errorlevel 8 (
    xcopy /E /Y /I /R /H "{new_exe_dir}\\*" "{current_exe_dir}\\" >> "{log_path}" 2>&1
)

if exist "{current_exe_dir}\\_internal" (
    echo Guncelleme basarili! >> "{log_path}"
    if exist "{current_exe_dir}\\_internal_old" rmdir /S /Q "{current_exe_dir}\\_internal_old" >nul 2>&1
) else (
    echo HATA: _internal kopyalanamadi! Geri aliniyor... >> "{log_path}"
    if exist "{current_exe_dir}\\_internal_old" move /Y "{current_exe_dir}\\_internal_old" "{current_exe_dir}\\_internal" >nul 2>&1
)

echo Uygulama yeniden baslatiliyor... >> "{log_path}"
timeout /t 1 /nobreak >nul 2>&1
start "" "{current_exe}"

(goto) 2>nul & del "%~f0"
"""

                with open(bat_path, "w", encoding="utf-8") as f:
                    f.write(bat_content)

                subprocess.Popen(
                    ["cmd.exe", "/c", bat_path],
                    shell=False,
                    creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, 'CREATE_NO_WINDOW') else 0
                )

                logger.info(f"Güncelleme .bat dosyası başlatıldı: {bat_path}")
                logger.info(f"Güncelleme log dosyası: {log_path}")

                QApplication.quit()
                import time; time.sleep(0.5); os._exit(0)
            else:
                logger.warning(f"İndirilen paket geçerli bir yürütülebilir program (.exe) içermiyor: {installer_path}")
                QMessageBox.warning(
                    active_win, "Güncelleme Dosyası Geçersiz",
                    "İndirilen güncelleme paketi geçerli bir kurulum programı içermiyor.\n"
                    "Lütfen sistem yöneticinizle iletişime geçin."
                )
        except Exception as e:
            logger.error(f"Kurulum başlatma hatası: {e}")
            QMessageBox.critical(active_win, "Hata", f"Kurulum başlatılamadı:\n{e}")

    def _send_heartbeat_async(self):
        """Arka planda sunucuya 'Ben hayattayım' sinyali gönderir"""
        def _task():
            try:
                url = f"{self.server_url}/api/v1/projects/{self.project_id}/heartbeat"
                payload = {
                    "license_key": self.license_key,
                    "version": self.current_version
                }
                requests.post(url, json=payload, timeout=4)
            except Exception:
                pass

        threading.Thread(target=_task, daemon=True).start()


# Tekil örnek
updater = UpdaterService()