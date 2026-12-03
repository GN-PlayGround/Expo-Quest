class NativeQrScanner {
  constructor({ videoEl, statusEl, onDetected }) {
    this.videoEl = videoEl;
    this.statusEl = statusEl;
    this.onDetected = onDetected;
    this.stream = null;
    this.rafId = null;
    this.detectTimerId = null;
    this.detector = null;
    this.canvasEl = null;
    this.running = false;
    this.busy = false;
    this._useServerMode = false;
    this._lastStoppedAt = 0;
  }

  static isSupported() {
    return typeof window !== "undefined" && "BarcodeDetector" in window;
  }

  _createDetector() {
    if (this.detector) return this.detector;
    try {
      this.detector = new window.BarcodeDetector({
        formats: ["qr_code", "code_128", "ean_13"],
      });
    } catch (_) {
      this.detector = new window.BarcodeDetector();
    }
    return this.detector;
  }

  _getCanvas() {
    if (!this.canvasEl) {
      this.canvasEl = document.createElement("canvas");
    }
    return this.canvasEl;
  }

  async _decodeFrameViaServer(sourceEl, srcW, srcH, maxDim = 720, quality = 0.85) {
    if (!srcW || !srcH) return { available: true, code: null };
    let w = srcW;
    let h = srcH;
    if (w > maxDim || h > maxDim) {
      if (w >= h) {
        h = Math.round((h * maxDim) / w);
        w = maxDim;
      } else {
        w = Math.round((w * maxDim) / h);
        h = maxDim;
      }
    }
    const canvas = this._getCanvas();
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(sourceEl, 0, 0, w, h);
    const dataUrl = canvas.toDataURL("image/jpeg", quality);

    const res = await fetch("/api/visitor/decode-qr", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ image_data: dataUrl }),
    });
    const payload = await res.json().catch(() => ({}));
    if (res.status === 501 || payload.available === false) {
      return { available: false, code: null, error: payload.error };
    }
    return {
      available: true,
      code: payload.code ? String(payload.code).trim() : null,
    };
  }

  async start() {
    if (this.running) {
      this.stop();
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      this._setStatus(
        "Kamera live tidak tersedia di browser/konteks ini (HTTP non-localhost). Gunakan Foto QR atau tempel kode QR stand di bawah.",
        true
      );
      return;
    }

    const sinceStop = Date.now() - this._lastStoppedAt;
    if (sinceStop < 120) {
      await new Promise((resolve) => setTimeout(resolve, 120 - sinceStop));
    }

    this._useServerMode = !NativeQrScanner.isSupported();

    try {
      if (!this._useServerMode) {
        this._createDetector();
      }
      this.stream = await navigator.mediaDevices.getUserMedia({
        video: {
          facingMode: { ideal: "environment" },
          width: { ideal: 1280 },
          height: { ideal: 720 },
        },
        audio: false,
      });

      const [track] = this.stream.getVideoTracks();
      if (track && typeof track.getCapabilities === "function" && typeof track.applyConstraints === "function") {
        try {
          const caps = track.getCapabilities();
          if (caps && Array.isArray(caps.focusMode) && caps.focusMode.includes("continuous")) {
            await track.applyConstraints({ advanced: [{ focusMode: "continuous" }] });
          }
        } catch (_) {
          // Focus mode constraint is best-effort only
        }
      }

      this.videoEl.srcObject = this.stream;
      this.videoEl.classList.remove("hidden");
      await this.videoEl.play();
      this.running = true;
      this.busy = false;
      this._setStatus("Kamera aktif. Arahkan ke QR Code stand produk (jarak ~15–25 cm)...", false);
      this._scheduleNextScan(this._useServerMode ? 350 : 60);
    } catch (err) {
      this._setStatus(
        `Gagal membuka kamera: ${err.message || err}. Anda tetap bisa memakai Foto QR atau memasukkan kode stand secara manual.`,
        true
      );
      this.stop();
    }
  }

  async scanFile(file) {
    if (!file) return;
    this.stop();
    this._setStatus("Membaca QR Code dari foto...", false);

    let bitmap = null;
    try {
      if (NativeQrScanner.isSupported()) {
        const detector = this._createDetector();
        let codes = [];
        if (typeof createImageBitmap === "function") {
          bitmap = await createImageBitmap(file);
          codes = await detector.detect(bitmap);
        } else {
          const img = await this._loadImageFile(file);
          codes = await detector.detect(img);
        }
        if (codes && codes.length > 0) {
          const rawValue = (codes[0].rawValue || "").trim();
          if (rawValue) {
            this._setStatus("QR Code terbaca dari foto. Memuat data stand...", false);
            this.onDetected(rawValue);
            return;
          }
        }
      }

      // Server-side fallback for browsers without BarcodeDetector (or when native detect missed)
      const imgEl = bitmap || (await this._loadImageFile(file));
      const srcW = imgEl.width || imgEl.naturalWidth || 0;
      const srcH = imgEl.height || imgEl.naturalHeight || 0;
      const srv = await this._decodeFrameViaServer(imgEl, srcW, srcH, 1024, 0.88);
      if (srv.code) {
        this._setStatus("QR Code terbaca dari foto. Memuat data stand...", false);
        this.onDetected(srv.code);
        return;
      }
      if (!srv.available) {
        this._setStatus(
          "Browser ini belum mendukung pembacaan QR foto otomatis dan decoder server tidak aktif. Tempel kode QR di bawah.",
          true
        );
        return;
      }
      this._setStatus(
        "QR Code tidak terbaca pada foto. Pastikan fokus jelas dan tidak silau, atau tempel kode QR di bawah.",
        true
      );
    } catch (err) {
      this._setStatus(`Gagal membaca foto QR: ${err.message || err}`, true);
    } finally {
      if (bitmap && typeof bitmap.close === "function") {
        bitmap.close();
      }
    }
  }

  _loadImageFile(file) {
    const imgUrl = URL.createObjectURL(file);
    return new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => {
        URL.revokeObjectURL(imgUrl);
        resolve(el);
      };
      el.onerror = (err) => {
        URL.revokeObjectURL(imgUrl);
        reject(err);
      };
      el.src = imgUrl;
    });
  }

  _scheduleNextScan(delayMs = 140) {
    if (!this.running) return;
    if (this.detectTimerId) {
      clearTimeout(this.detectTimerId);
    }
    this.detectTimerId = setTimeout(() => {
      if (!this.running) return;
      this.rafId = requestAnimationFrame(() => this._scanLoop());
    }, delayMs);
  }

  async _scanLoop() {
    if (!this.running) return;
    const nextDelay = this._useServerMode ? 700 : 140;
    if (this.busy) {
      this._scheduleNextScan(nextDelay);
      return;
    }

    this.busy = true;
    try {
      if (this.videoEl && this.videoEl.readyState >= 2 && this.videoEl.videoWidth > 0) {
        if (!this._useServerMode) {
          const codes = await this.detector.detect(this.videoEl);
          if (codes && codes.length > 0) {
            const rawValue = (codes[0].rawValue || "").trim();
            if (rawValue) {
              this.stop();
              this._setStatus("QR Code terdeteksi. Memuat data stand...", false);
              this.onDetected(rawValue);
              return;
            }
          }
        } else {
          const srv = await this._decodeFrameViaServer(
            this.videoEl,
            this.videoEl.videoWidth,
            this.videoEl.videoHeight,
            720,
            0.82
          );
          if (!this.running) return;
          if (!srv.available) {
            this.stop();
            this._setStatus(
              "Browser ini belum mendukung BarcodeDetector dan decoder QR server belum aktif. Gunakan Foto QR/Chrome atau tempel kode QR di bawah.",
              true
            );
            return;
          }
          if (srv.code) {
            this.stop();
            this._setStatus("QR Code terdeteksi. Memuat data stand...", false);
            this.onDetected(srv.code);
            return;
          }
        }
      }
    } catch (_) {
      // Keep scanning frames
    } finally {
      this.busy = false;
    }
    this._scheduleNextScan(nextDelay);
  }

  stop() {
    this.running = false;
    this.busy = false;
    this._lastStoppedAt = Date.now();
    if (this.detectTimerId) {
      clearTimeout(this.detectTimerId);
      this.detectTimerId = null;
    }
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
    if (this.stream) {
      for (const track of this.stream.getTracks()) {
        try {
          track.stop();
        } catch (_) {}
      }
      this.stream = null;
    }
    if (this.videoEl) {
      try {
        this.videoEl.pause();
      } catch (_) {}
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
