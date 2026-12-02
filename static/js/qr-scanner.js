class NativeQrScanner {
  constructor({ videoEl, statusEl, onDetected }) {
    this.videoEl = videoEl;
    this.statusEl = statusEl;
    this.onDetected = onDetected;
    this.stream = null;
    this.rafId = null;
    this.detector = null;
    this.running = false;
  }

  isSupported() {
    return Boolean(
      navigator.mediaDevices &&
        navigator.mediaDevices.getUserMedia &&
        "BarcodeDetector" in window
    );
  }

  async start() {
    if (this.running) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      this._setStatus(
        "Kamera web tidak tersedia di browser/konteks ini (HTTP non-localhost). Gunakan kamera HP langsung untuk scan QR atau ketik kode stand di bawah.",
        true
      );
      return;
    }

    if (!("BarcodeDetector" in window)) {
      this._setStatus(
        "Browser ini belum mendukung BarcodeDetector bawaan (coba Chrome/Edge/Android), atau scan QR langsung dari aplikasi kamera HP Anda lalu ketik kode stand.",
        true
      );
      return;
    }

    try {
      this.detector = new window.BarcodeDetector({
        formats: ["qr_code", "code_128", "ean_13"],
      });
      this.stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: "environment" } },
        audio: false,
      });
      this.videoEl.srcObject = this.stream;
      this.videoEl.classList.remove("hidden");
      await this.videoEl.play();
      this.running = true;
      this._setStatus("Kamera aktif. Arahkan ke QR/Barcode stand produk...", false);
      this._scanLoop();
    } catch (err) {
      this._setStatus(
        `Gagal membuka kamera: ${err.message || err}. Anda tetap bisa memasukkan kode stand secara manual.`,
        true
      );
      this.stop();
    }
  }

  async _scanLoop() {
    if (!this.running) return;
    try {
      if (this.videoEl.readyState >= 2) {
        const codes = await this.detector.detect(this.videoEl);
        if (codes && codes.length > 0) {
          const rawValue = (codes[0].rawValue || "").trim();
          if (rawValue) {
            this.stop();
            this._setStatus(`Barcode terdeteksi: ${rawValue}`, false);
            this.onDetected(rawValue);
            return;
          }
        }
      }
    } catch (_) {
      // Keep scanning frames
    }
    this.rafId = requestAnimationFrame(() => this._scanLoop());
  }

  stop() {
    this.running = false;
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
    if (this.stream) {
      for (const track of this.stream.getTracks()) {
        track.stop();
      }
      this.stream = null;
    }
    if (this.videoEl) {
      this.videoEl.srcObject = null;
      this.videoEl.classList.add("hidden");
    }
  }

  _setStatus(text, isWarning) {
    if (!this.statusEl) return;
    this.statusEl.textContent = text;
    this.statusEl.style.color = isWarning ? "#b45309" : "#047857";
  }
}
