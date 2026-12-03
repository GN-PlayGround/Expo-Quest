# ExpoQuest — Sistem Informasi Pameran Karya Mahasiswa SI UINSA

![Build Status](https://img.shields.io/badge/build-ready-10b981)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776ab)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Shared%20DB-336791)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)

Platform web interaktif untuk manajemen pameran karya mahasiswa (IS Capstone & IoT) Program Studi Sistem Informasi UIN Sunan Ampel Surabaya, dilengkapi QR Code dinamis anti-kecurangan, penilaian 1–10 bintang, analisis sentimen masukan, 10 lencana pencapaian, dan pemeringkatan otomatis.

---

## Daftar Isi

1. [Latar Belakang, Tujuan & Fitur Utama](#latar-belakang-tujuan--fitur-utama)
2. [Pratinjau Antarmuka](#pratinjau-antarmuka)
3. [Tech Stack & Arsitektur Sistem](#tech-stack--arsitektur-sistem)
4. [Prasyarat & Instalasi Lokal](#prasyarat--instalasi-lokal)
5. [Panduan Konfigurasi Environment (.env)](#panduan-konfigurasi-environment-env)
6. [Akses Demo & Skenario Pengujian](#akses-demo--skenario-pengujian)
7. [Panduan Deployment (Docker & Portainer Lab SINF)](#panduan-deployment-docker--portainer-lab-sinf)
8. [Dokumentasi API Ringkas](#dokumentasi-api-ringkas)
9. [Struktur Direktori](#struktur-direktori)
10. [Panduan Kontribusi & Lisensi](#panduan-kontribusi--lisensi)
11. [Tim Pengembang](#tim-pengembang)

---

## Latar Belakang, Tujuan & Fitur Utama

Pada pameran karya mahasiswa Program Studi Sistem Informasi UIN Sunan Ampel Surabaya, penilaian konvensional rentan terhadap duplikasi suara, pengisian dari luar lokasi acara, dan kurangnya umpan balik terstruktur. **ExpoQuest** menyelesaikan masalah tersebut dengan alur berbasis peran (*Multi-Role*):

- **Mahasiswa Pengunjung (`visitor`)**:
  - Masuk cepat tanpa email/password menggunakan **Nama, NIM, Fakultas, Prodi, Foto Profil**, serta kunci perangkat (`device_id`) dan **antrian masuk otomatis** saat trafik padat.
  - **Scan QR Dinamis (berubah tiap 60 detik)** di layar tenan untuk memastikan penilaian dilakukan langsung di lokasi pameran (dilengkapi *scan pass* 10 menit saat menulis ulasan).
  - **Rating 1–10 Bintang** beserta kritik/saran, rekomendasi rute stand berikutnya, **10 Lencana Tantangan** dengan modal detail, Ranking Personal setelah 10 tenan, dan **Kartu Pencapaian PNG** siap bagikan.
- **Pemilik Tenan (`owner`)**:
  - Menampilkan **QR Code Dinamis 60 detik** langsung dari HP/laptop stand, memantau rata-rata rating 1–10, distribusi skor `10 ★`–`1 ★`, serta masukan pengunjung **secara anonim** dengan pagination & pencarian.
- **Dosen / Pimpinan (`dosen`) & Super Admin (`admin`)**:
  - Memantau **Live Ranking** real-time (Gabungan, IS Capstone, IoT), mengatur jadwal jam operasional pameran (WIB), mengaktifkan/menonaktifkan mode QR Dinamis, mengatur batas antrian masuk, serta **Import Akun Massal (.xlsx / .csv)** untuk tenan dan dosen sekaligus.
- **Layar Publik (`/`):**
  - Podium Top 3 & Papan Peringkat Global dengan snapshot berkala 1 jam sekali, topik ulasan populer, QR akses masuk, dan katalog 10 lencana.

---

## Pratinjau Antarmuka

| Halaman | Rute | Keterangan |
| :--- | :--- | :--- |
| Papan Peringkat Publik | `/` | Podium Top 3, tabel peringkat global ber-pagination, dan katalog 10 lencana |
| Portal Mahasiswa | `/visitor/login` & `/visitor.html` | Scan QR kamera HP, rating 1–10 bintang, 10 lencana, rute rekomendasi, riwayat |
| Dashboard Tenan | `/owner/login` & `/owner.html` | QR dinamis rotasi 60 detik, statistik bintang 1–10, ulasan anonim |
| Monitoring Admin & Dosen | `/admin/login` & `/admin.html` | Live ranking, pengaturan jadwal/QR/antrian, import akun `.xlsx`/`.csv`, pagination |

---

## Tech Stack & Arsitektur Sistem

- **Backend**: Python 3.12+ (`http.server.ThreadingHTTPServer`, `hashlib`, `hmac`, `csv`)
- **Database Driver**: PostgreSQL via `psycopg >= 3.2` dan `psycopg_pool >= 3.2`
- **Object Storage**: MinIO S3-compatible via `minio >= 7.2` (dengan AWS SigV4 fallback & disk lokal fallback)
- **Environment Loader**: `python-dotenv >= 1.0`
- **Excel Parser & Generator**: `openpyxl >= 3.1`
- **Frontend**: HTML5, CSS3 responsif (mobile-first), Vanilla JavaScript ES6+ (`BarcodeDetector` QR scanner & Canvas PNG generator)
- **Container & CI/CD**: Docker (`python:3.12-slim`), Docker Compose, GitHub Actions (`ghcr.io`), Portainer Stack (terhubung ke Shared PostgreSQL Lab SINF)

---

## Prasyarat & Instalasi Lokal

### Prasyarat Minimum
- Python >= 3.11 (disarankan 3.12+)
- PostgreSQL >= 14 (untuk pengujian lokal tanpa Docker)
- Docker >= 24 & Docker Compose v2 (untuk pengujian container lokal)

### Menjalankan Secara Lokal (Python)
1. Clone repository dan masuk ke direktori proyek:
   ```bash
   git clone https://github.com/Nidzom1505/Game-pameran.git
   cd Game-pameran
   ```
2. Pasang dependensi:
   ```bash
   pip install -r requirements.txt
   ```
3. Salin `.env.example` menjadi `.env` lalu isi kredensial PostgreSQL lokal Anda.
4. Jalankan server:
   ```bash
   python app.py
   ```
5. Buka `http://localhost:8080`.

### Pengujian Lokal di Atas Docker (Tanpa Service Database di Compose)
Sesuai aturan Lab SINF, `docker-compose.yml` tidak menyertakan service database. Untuk uji container lokal terhubung ke PostgreSQL host:
```bash
docker compose --env-file .env up --build
```
*(Pastikan pada `.env` lokal, `DB_HOST=host.docker.internal` agar container dapat menghubungi PostgreSQL di laptop Anda).*

---

## Panduan Konfigurasi Environment (.env)

| Variabel | Contoh Nilai | Fungsi |
| :--- | :--- | :--- |
| `DB_HOST` | `10.x.x.x` | Alamat host Shared PostgreSQL dari Asisten Lab SINF |
| `DB_PORT` | `5432` | Port PostgreSQL Shared Database |
| `DB_NAME` | `db_expoquest` | Nama database yang dialokasikan untuk proyek |
| `DB_USER` | `user_expoquest` | Username database |
| `DB_PASSWORD` | `(rahasia)` | Password database (diisi di menu Environment Variables Portainer) |
| `MINIO_ENDPOINT` | `minio.sinflab.my.id` | Host/port MinIO untuk simpan foto profil mahasiswa (opsional) |
| `MINIO_ACCESS_KEY` | `(dari admin)` | Access key / username MinIO |
| `MINIO_SECRET_KEY` | `(rahasia)` | Secret key / password MinIO |
| `MINIO_BUCKET` | `expoquest-avatars` | Nama bucket MinIO (misal `bucket-arsip-mhs-sad-2226`) |
| `MINIO_PREFIX` | `avatars` | Subfolder di dalam bucket (misal `expoquest/foto-mahasiswa`) |
| `MINIO_SECURE` | `true` / `false` | Gunakan `true` jika endpoint MinIO memakai HTTPS |
| `PAMERAN_HOST` | `0.0.0.0` | Alamat bind HTTP server di dalam container |
| `PAMERAN_PORT` | `8080` | Port internal aplikasi Python di dalam container |
| `APP_PORT` | `8080` | Port publik container sesuai alokasi formulir lab |
| `APP_IMAGE` | `ghcr.io/<user>/<repo>:latest` | Nama image hasil build GitHub Actions |

---

## Akses Demo & Skenario Pengujian

### Akun Demo Bawaan
- **Super Admin**: `admin` / `admin123` (`/admin/login`)
- **Dosen / Pimpinan**: `dosen1` / `dosen123` (`/admin/login`)
- **Tenan Demo**: `owner1` s.d. `owner4` / `owner123` (`/owner/login`, kode `STAND-01` s.d. `STAND-04`)
- **Mahasiswa Pengunjung**: Daftar langsung di `/visitor/login` tanpa password.

### Pemeriksaan & Verifikasi Otomatis
```bash
python -m py_compile app.py db.py qr.py ranking.py
```

---

## Panduan Deployment (Docker & Portainer Lab SINF)

1. Pastikan workflow `.github/workflows/docker-build.yml` sudah sukses menghasilkan package di GitHub Container Registry (`ghcr.io/nidzom1505/game-pameran:latest`) dan file `.env` tidak ikut ter-commit.
2. Hubungi Admin/Asisten Lab SINF (`labsifst@gmail.com`) dengan mengirim file `.env` + invite kolaborator repo `labsifst`, serta isi formulir deployment untuk mendapatkan kredensial **Shared PostgreSQL** dan **Port**.
3. Login ke `portainer.sinflab.my.id` (OAuth SINF Gate), pilih environment `[53] AST-RSC-ALL-DOCKER` -> **Stacks** -> **+ Add stack**.
4. Isi nama stack mengikuti nama repository huruf kecil (`game-pameran`), pilih **Build method: Repository**, masukkan URL repository `https://github.com/Nidzom1505/Game-pameran`, dan biarkan Compose path `docker-compose.yml`.
5. Tambahkan seluruh **Environment variables** (`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `APP_PORT`, `APP_IMAGE`) langsung di Portainer, lalu klik **Deploy the stack**.

---

## Dokumentasi API Ringkas

| Method & Endpoint | Akses | Deskripsi |
| :--- | :--- | :--- |
| `GET /api/public/ranking` | Publik | Snapshot peringkat global, statistik, dan katalog lencana |
| `POST /api/visitor/enter` | Publik | Login/registrasi mahasiswa + pengecekan antrian & device lock |
| `GET /api/visitor/stand?code=` | Mahasiswa | Validasi QR dinamis 60 detik & profil stand |
| `POST /api/visitor/review` | Mahasiswa | Kirim rating 1–10 bintang, ulasan, dan buka lencana |
| `GET /api/owner/dashboard?page=&q=` | Tenan | Statistik rating 1–10 & daftar masukan anonim ber-pagination |
| `GET /api/owner/qr` | Tenan | SVG QR Code dinamis 60 detik dengan header sisa waktu |
| `GET /api/admin/overview` | Admin/Dosen | Ringkasan monitoring, jadwal, pengaturan, dan live data |
| `GET /api/admin/visitors?page=&q=` | Admin/Dosen | Daftar mahasiswa ber-pagination & pencarian |
| `GET /api/admin/reviews?page=&q=` | Admin/Dosen | Daftar ulasan ber-pagination & pencarian |
| `POST /api/admin/import-excel` | Admin | Import akun massal Tenan & Dosen dari file `.xlsx` / `.csv` |

---

## Struktur Direktori

```text
.
├── .github/workflows/
│   └── docker-build.yml   # Build & push image otomatis ke GHCR
├── static/
│   ├── css/style.css      # Stylesheet responsif mobile-first
│   ├── js/
│   │   ├── common.js      # Komponen UI, ikon lencana SVG, pagination, share card
│   │   └── qr-scanner.js  # Pemindai QR kamera native
│   ├── index.html         # Dashboard peringkat publik
│   ├── visitor-login.html # Masuk/daftar mahasiswa & antrian
│   ├── visitor.html       # Scan QR, rating 1–10 bintang, lencana, riwayat
│   ├── owner-login.html   # Masuk portal tenan
│   ├── owner.html         # QR dinamis 60 detik & ulasan anonim
│   ├── admin-login.html   # Masuk portal pimpinan & admin
│   └── admin.html         # Monitoring live, import akun massal, pengaturan
├── app.py                 # HTTP server, REST API, QR HMAC, import Excel/CSV
├── db.py                  # Koneksi pool PostgreSQL, skema & migrasi tabel
├── qr.py                  # Generator QR Code SVG pure-Python
├── ranking.py             # Mesin analisis sentimen & pemeringkatan
├── storage.py             # Penyimpanan foto profil MinIO (S3) & fallback lokal
├── Dockerfile             # Image container produksi Python 3.12
├── docker-compose.yml     # Definisi stack Portainer (tanpa service DB)
├── .env.example           # Template konfigurasi environment
├── requirements.txt       # Daftar dependensi Python
├── LICENSE                # Lisensi MIT
└── README.md              # Dokumentasi lengkap proyek
```

---

## Panduan Kontribusi & Lisensi

- Gunakan branch fitur terpisah (`feat/...`, `fix/...`) dan pastikan `python -m py_compile app.py db.py qr.py ranking.py` lulus sebelum membuat Pull Request ke `main`.
- Proyek ini dilisensikan di bawah [MIT License](./LICENSE).

---

## Tim Pengembang

Prodi Sistem Informasi — Fakultas Sains dan Teknologi, UIN Sunan Ampel Surabaya:
- **Tim ExpoQuest SI UINSA** — Silakan lengkapi daftar Nama Lengkap, NIM, dan peran teknis masing-masing anggota tim sebelum pengumpulan akhir.
