# ExpoQuest — Web Game Pameran Karya Mahasiswa

Aplikasi web interaktif untuk acara pameran karya mahasiswa menggunakan **Python (standard library + SQLite)** dan **HTML/CSS/JavaScript native** tanpa framework eksternal.

## Fitur Utama (3 Role)

1. **Pengunjung Produk (Tanpa Password)**
   - Masuk/daftar sekali langkah cukup mengisi **Nama, NIM, Fakultas, dan Prodi** tanpa password (sesi tersimpan via cookie selama 7 hari; masuk kembali cukup memakai NIM & Nama yang sama).
   - Scan **QR/Barcode** stand produk (menggunakan kamera browser `BarcodeDetector`, scan langsung dari kamera HP ke URL stand, atau input kode stand manual).
   - Memberikan **rating (1–5 bintang)** dan **ulasan (kritik & saran)**.
   - Mengumpulkan **lencana stand** dari setiap stand yang dikunjungi serta **lencana pencapaian (milestone)**.
   - Melihat **Dashboard Perankingan (TF-IDF + BM25F)** yang diperbarui setiap **1 jam sekali**.

2. **Pemilik Produk**
   - Login dengan username & password akun yang dibuatkan oleh Super Admin.
   - Mendapatkan **QR/Barcode SVG unik** untuk standnya (bisa diperbesar, dicetak poster, dan diunduh).
   - Melihat statistik rating & daftar ulasan (kritik & saran) **secara anonim** (identitas pengunjung tidak dikirim maupun ditampilkan di UI).
   - Melihat **Dashboard Perankingan (TF-IDF + BM25F)** yang diperbarui setiap **1 jam sekali**.

3. **Super Admin**
   - Melihat ringkasan keseluruhan (total stand, pengunjung, ulasan, dan detail audit seluruh ulasan/pengunjung).
   - Menambahkan (dan menghapus) akun **Pemilik Produk** beserta data stand & lencana.
   - Melihat **Dashboard Perankingan (TF-IDF + BM25F)** (serta opsi paksa refresh snapshot peringkat bila panitia membutuhkan).

## Algoritma Perankingan (`ranking.py`)
Menggunakan **TF-IDF + BM25F Hybrid Multi-Field Global Ranking**:
- **40%** BM25F Multi-Field (`comments` w=3.0, `name` w=2.5, `tags/category` w=2.0, `description` w=1.2) terhadap kata kunci global TF-IDF
- **20%** Informativitas leksikal komentar (TF-IDF richness & keragaman kosakata)
- **25%** Bayesian Average Rating ($C = 3.0$)
- **15%** Jumlah kunjungan/ulasan terverifikasi (skala logaritmik)

## Cara Menjalankan

```bash
python app.py
```

Lalu buka browser ke `http://localhost:8000`.

### Akun Demo Bawaan
- **Super Admin**: `admin` / `admin123`
- **Pemilik Produk 1 (`STAND-01`)**: `owner1` / `owner123`
- **Pemilik Produk 2 (`STAND-02`)**: `owner2` / `owner123`
- **Pemilik Produk 3 (`STAND-03`)**: `owner3` / `owner123`
- **Pengunjung**: langsung masuk di tab **Pengunjung (Tanpa Password)** (`Nama`, `NIM`, `Fakultas`, `Prodi`).
