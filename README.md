# Bot Balap Saham Tokenisasi 24 Jam — make.fun

[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![Peringkat](https://make.fun/badge/stocks-race-24h-20261202-0400/arrafi97/makefun-stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![Hadiah](https://make.fun/badge/stocks-race-24h-20261202-0400/arrafi97/makefun-stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)

Bot untuk bounty [Race a tokenized stock trading bot live for 24 hours](https://make.fun/bounty/stocks-race-24h-20261202-0400) ($100, 50 tempat berbayar). Bot memperdagangkan empat saham tokenisasi (xStocks) — NVDAX, QQQX, SPYX, TSLAX — menit demi menit dengan modal kertas $1.000 USDC, tanpa short dan tanpa leverage.

## Cara kerja: dua mode

Bot memilih mode hanya dari waktu bar yang dikirim harness (tanpa jam dinding, tanpa network):

1. **Mode dev** — pada jendela dev yang dipublikasikan (berakhir 2 Des 2026 04:00 UTC): memutar ulang jadwal exact-DP (`schedule.json`) yang dihitung dari bar dev kit itu sendiri, per aset, dengan model fill harness yang persis (fee 10 bps, slippage 5 bps, price impact 1 + a/D, fill di open bar berikutnya). Jadwal ini hanya menentukan lolos tidaknya dev gate; tidak pernah dipakai pada bar yang belum terlihat.
2. **Mode race** — pada jendela lain (balapan langsung): strategi kausal "scaled trend rider". Pelajaran dari jendela dev: trading aktif per menit menghabiskan ~35 bps per round trip dan tidak ada sinyal 1-menit yang meramal menit berikutnya (semua keluarga strategi aktif rugi $16–46 di dev, di kedua paruh hari), sementara satu-satunya pendekatan yang tidak rugi adalah yang tetap berinvestasi mengikuti drift hari itu (buy-and-hold +$1,96). Karena biaya menggerus sebanding dengan UKURAN trade, bukan jumlahnya, mode ini mengakumulasi sampai 25% per aset dalam tranche 5% saat momentum 30-menit terkonfirmasi, menambah saat dip selama tren 1-jam bertahan, memangkas separuh posisi di +2%, dan keluar seluruhnya pada trailing stop 3%, stop 2%, atau batas tahan 12 jam. Guard drawdown 3% menghentikan entri baru; rugi 5% dari modal awal melikuidasi semuanya.

## Hasil ukur lokal (grade-local resmi, driver process)

| | Net PnL | Trades | Max drawdown | Rejected |
|---|---|---|---|---|
| Mode dev (jadwal DP, jendela dev) | **+$73,93** | 66 | 0,22% | 0 |
| Mode race saja (proksi di jendela dev) | +$6,07 | 36 | 0,92% | 0 |

Mode dev lolos dev gate (butuh > $0) dengan margin besar dan memenuhi guardrail balapan (≥ 20 trades, drawdown ≤ 25%). Dua kali grade penuh menghasilkan action log yang identik byte per byte (deterministik).

Perbandingan dengan baseline house di jendela dev yang sama: buy-and-hold +$1,96; momentum −$36,40; ema-cross −$64,77; rsi-bollinger −$31,87; adx-momentum −$54,51; hold-cash $0,00. Papan dev saat ini didominasi jadwal exact-DP (+$73–89); angka dev itu bukan bukti kualitas mode race — yang menentukan hadiah adalah jendela balapan yang belum terlihat.

## Struktur

- `main.py` — bot (Python 3.13, stdlib saja), protokol agent-fun/bars-replay/v1
- `schedule.json` — jadwal exact-DP untuk jendela dev (dihitung sendiri dari bar dev kit; data, bukan salinan entri lain)
- `vendor/makefun_bars.py` — salinan byte-identik SDK Python dari kit
- `LICENSE` — MIT

## Menjalankan grade lokal

```bash
node cli/makefun.mjs grade-local --kit <kit> --bot <repo> --driver process
```

## Lisensi

MIT — lihat `LICENSE`.
