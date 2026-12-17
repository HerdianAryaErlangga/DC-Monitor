# DC Monitor

Dashboard monitoring data center berbasis **Python Flask** dan **API Proxmox VE**. Setiap node Proxmox ditampilkan sebagai unit server di dalam rak, lengkap dengan lampu LED dan meter bersegmen, sehingga kondisi infrastruktur bisa dibaca sekilas. Jika terjadi masalah, aplikasi mengirim notifikasi ke Telegram.

![Tampilan DC Monitor](docs/screenshot.png)

## Fitur

- **Tampilan rak server**: tiap node punya LED status, meter CPU/RAM/Disk, dan grafik CPU 1 jam terakhir
- **Daftar VM dan container (LXC)**: status, CPU, RAM, uptime, dengan fitur pencarian
- **Monitoring storage**: bar pemakaian per storage
- **Alert otomatis** dengan notifikasi **Telegram**, termasuk pesan saat kondisi sudah pulih
- **Riwayat kejadian** dan riwayat CPU/RAM (SQLite, 7 hari)
- **Hanya akses baca**: memakai API token dengan role `PVEAuditor`, tidak bisa mengubah server
- **Ringan dan offline-friendly**: frontend HTML/CSS/JS murni tanpa CDN

## Cara kerja

```
Proxmox API  ->  poller (requests)  ->  snapshot di memori  ->  Flask API  ->  browser
                       |                        |
                    SQLite                 AlertEngine  ->  Telegram Bot API
```

1. Poller memanggil `GET /api2/json/cluster/resources` setiap 15 detik.
2. Data diolah menjadi snapshot (node, guest, storage), sampel CPU/RAM disimpan ke SQLite.
3. `AlertEngine` membandingkan snapshot dengan batas yang diatur. Pesan hanya dikirim saat status **berubah** (muncul atau pulih), jadi tidak ada pesan berulang.
4. Browser mengambil `/api/overview` setiap 5 detik dan menggambar ulang dashboard.

## Teknologi

| Komponen | Kegunaan |
|---|---|
| Proxmox VE (REST API) | Sumber data |
| Python 3, Flask, requests | Backend dan pemanggilan API |
| SQLite | Riwayat metrik dan kejadian |
| HTML, CSS, JavaScript | Dashboard |
| gunicorn, systemd | Menjalankan sebagai service |
| Telegram Bot API | Notifikasi |

## Kebutuhan

- Proxmox VE 7 atau 8
- AlmaLinux 9 (atau distro Linux lain) dengan Python 3.9+, dijalankan di VM atau container LXC
- Akses jaringan dari mesin monitor ke host Proxmox (port 8006)

## Instalasi

### 1. Buat API token di Proxmox

1. **Datacenter > Permissions > Users**: buat user `monitor@pve`.
2. **Datacenter > Permissions > API Tokens**: buat token `monitoring`, **hilangkan centang Privilege Separation**, dan simpan secret-nya.
3. **Datacenter > Permissions > Add > User Permission**: path `/`, user `monitor@pve`, role `PVEAuditor`, centang Propagate.

Tes token (gunakan kutip tunggal karena ada tanda `!`):

```bash
curl -k -H 'Authorization: PVEAPIToken=monitor@pve!monitoring=SECRET_ANDA' \
  https://IP-PROXMOX:8006/api2/json/cluster/resources
```

### 2. Pasang aplikasi

```bash
dnf install -y python3 python3-pip git
useradd -r -m -d /opt/dcmon dcmon
git clone https://github.com/USERNAME/dc-monitor.git /opt/dcmon
cd /opt/dcmon
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env
nano .env
chown -R dcmon:dcmon /opt/dcmon
chmod 600 /opt/dcmon/.env
```

Ganti `USERNAME` dengan nama akun GitHub Anda.

### 3. Jalankan

Uji manual:

```bash
cd /opt/dcmon
sudo -u dcmon bash -c 'set -a; source .env; set +a; venv/bin/python app.py'
```

Sebagai service:

```bash
cp dcmon.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now dcmon
```

Buka `http://IP-SERVER:8080`. Jika firewalld aktif, buka port dengan `firewall-cmd --permanent --add-port=8080/tcp && firewall-cmd --reload`.

## Konfigurasi

Semua pengaturan ada di file `.env` (lihat `.env.example`).

| Variabel | Keterangan | Bawaan |
|---|---|---|
| `PVE_HOST` | IP host Proxmox | `192.168.1.10` |
| `PVE_PORT` | Port API Proxmox | `8006` |
| `PVE_TOKEN_ID` | Format `user@pve!namatoken` | - |
| `PVE_TOKEN_SECRET` | Secret token | - |
| `PVE_VERIFY_SSL` | Verifikasi sertifikat SSL | `false` |
| `POLL_SECONDS` | Interval pengambilan data | `15` |
| `CPU_LIMIT` | Batas CPU node (%) | `90` |
| `CPU_SUSTAINED_POLLS` | Poll berturut-turut sebelum alert CPU | `4` |
| `MEM_LIMIT` | Batas RAM node (%) | `90` |
| `DISK_LIMIT` | Batas storage dan disk root (%) | `85` |
| `HISTORY_DAYS` | Lama riwayat disimpan | `7` |
| `TELEGRAM_BOT_TOKEN` | Token bot dari @BotFather | kosong |
| `TELEGRAM_CHAT_ID` | ID chat atau grup tujuan | kosong |
| `TELEGRAM_NOTIFY_WARN` | Kirim juga alert level peringatan | `false` |

## Notifikasi Telegram

1. Buat bot lewat **@BotFather** (`/newbot`) dan salin token.
2. Buka bot Anda, tekan **Start**, lalu kirim satu pesan.
3. Ambil chat ID:
   ```bash
   curl -s 'https://api.telegram.org/botTOKEN/getUpdates'
   ```
   Cari angka setelah `"chat":{"id":`. Perhatikan kata `bot` menempel di depan token.
4. Isi `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID` di `.env`, lalu `systemctl restart dcmon`.

## Aturan alert

| Kondisi | Level |
|---|---|
| API Proxmox tidak terjangkau | Kritis |
| Node offline | Kritis |
| Storage atau disk root >= `DISK_LIMIT` | Kritis |
| CPU node >= `CPU_LIMIT` selama `CPU_SUSTAINED_POLLS` poll berturut-turut | Peringatan |
| RAM node >= `MEM_LIMIT` | Peringatan |
| VM/LXC yang tadinya berjalan lalu berhenti | Peringatan |

Alert level peringatan hanya tampil di dashboard, kecuali `TELEGRAM_NOTIFY_WARN=true`. VM yang sengaja dimatikan akan memicu alert "berhenti" sampai dinyalakan lagi atau service di-restart.

## Endpoint

| Endpoint | Fungsi |
|---|---|
| `/` | Dashboard |
| `/api/overview` | Snapshot node, guest, storage, dan alert aktif |
| `/api/history/<node>?minutes=60` | Riwayat CPU/RAM node |
| `/api/events` | Riwayat kejadian |
| `/healthz` | Pemeriksaan kesehatan aplikasi |

## Struktur proyek

```
dc-monitor/
├── app.py               # poller, AlertEngine, SQLite, endpoint Flask
├── templates/
│   └── index.html       # dashboard (HTML/CSS/JS)
├── requirements.txt
├── .env.example         # contoh konfigurasi
├── dcmon.service        # unit systemd
└── README.md
```

## Keamanan

- Token API hanya memiliki hak baca (`PVEAuditor`).
- **Jangan unggah file `.env` ke GitHub.** Repositori ini menyertakan `.gitignore` yang mengecualikannya. Jika secret pernah ter-commit, buat ulang token di Proxmox dan Telegram.
- Dashboard belum memiliki login. Untuk jaringan yang tidak sepenuhnya tepercaya, letakkan di belakang reverse proxy (misalnya nginx dengan basic auth dan HTTPS).
- Untuk produksi, pasang monitor di mesin terpisah dari cluster yang dipantau agar tetap hidup saat cluster bermasalah.

## Keterbatasan

- Suhu dan kipas tidak tersedia dari API Proxmox (perlu IPMI atau SNMP).
- Satu cluster Proxmox per instance.
- Belum ada autentikasi bawaan.

## Rencana pengembangan

- [ ] Login admin dan dukungan HTTPS
- [ ] Monitoring suhu lewat IPMI atau SNMP
- [ ] Cek layanan (ping, port, HTTP)
- [ ] Dukungan banyak cluster
- [ ] Notifikasi email

## Lisensi

Tentukan lisensi sebelum dipublikasikan, misalnya [MIT](https://choosealicense.com/licenses/mit/).

## Penulis

Nama Anda, institusi atau tahun (isi sendiri).
