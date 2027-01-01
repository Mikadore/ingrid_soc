# DE10-Nano Sv39 + PLIC + OpenSBI On-Board Verification Runbook

This runbook documents the supervised host-build, Quartus timing gate, and
DE10-Nano hardware verification steps for the triple-stage boot chain:

```text
BRAM stage-0 (0x0000, BOOT_FLAG_OPENSBI)
  -> OpenSBI v1.6 fw_jump.bin (0x8000_0000, DTB @ 0x801F_0000)
  -> S-mode Zig kernel-opensbi.bin (0x8020_0000, PLIC Context 1 SEIP + SBI v2.0 DBCN/TIME/SRST)
```

> [!NOTE]
> **Verified on live DE10-Nano silicon (`c44bfc2`, 2026-12-31):** Both the
> 4-corner 50 MHz Quartus GHRD compile/STA (`Slow 100C`: 50.63 MHz `+0.250 ns`,
> `Slow -40C`: 50.34 MHz `+0.136 ns`, `TNS = 0.000 ns` across all 4 corners,
> `14,242 ALMs (34%)`, `54 M10Ks (10%)`, ASM checksum `0x03DE433E`) and live
> DE10-Nano + Pi Zero 2 W hardware bring-up (triple-stage OpenSBI v1.6 →
> S-mode Zig kernel with live `frame_alloc` and hardware Sv39 `satp`, direct
> S-mode PLIC `SEIP` UART RX + Mailbox IPC v2, GIC SPI `43`, and repeatable
> staged warm reboot with DDR3 canary persistence) have been completed and
> recorded in
> [37-sv39-plic-opensbi-board-bringup.md](../history/bringup-log/37-sv39-plic-opensbi-board-bringup.md).
> Post-Experiment-40 RTL closes 4-corner Cyclone V STA at **`80.0 MHz`**
> (`81.87 MHz` Slow `100 °C` / `82.22 MHz` Slow `−40 °C`, `TNS = 0.000 ns`,
> `25.70` S-mode / `25.95` M-mode CoreMark on live DE10-Nano silicon; see
> [40-80mhz-fmax-pll-and-live-board-bench.md](../history/experiments/40-80mhz-fmax-pll-and-live-board-bench.md);
> fresh OpenSBI/Linux re-bring-up at 80 MHz remains an explicit operator step).
> Never program hardware or write to an SD card implicitly; every step below
> remains operator-explicit.

## 1. Host Artifact Build & Supervised 4-Corner 50 MHz Quartus STA

Ensure all host prerequisites are present (`uv run ingrid doctor`), fetch the
pinned OpenSBI source checkout if not already present, and build every software
and FPGA artifact through the Ninja graph:

```sh
# 1. Fetch pinned upstream OpenSBI v1.6 checkout (one-time)
uv run ingrid sources fetch --source opensbi

# 2. Build Spade RTL, DTB, OpenSBI fw_jump.bin, Zig firmware, and ARM HPS CLI
uv run ingrid build spade
uv run ingrid build dtb
uv run ingrid build opensbi
uv run ingrid build firmware
uv run ingrid build hps

# 3. Supervised Platform Designer generation + 4-corner 50 MHz Quartus compile & STA
uv run ingrid build soc
```

Verify timing closure across all four Cyclone V corners before staging any
bitstream to the DE10-Nano:

```sh
# Check 4-corner setup/hold summary (target: 50 MHz core_pll, TNS = 0.000 ns)
grep -E "Worst-case (Setup|Hold) Slack|TNS" \
  build/ghrd/output_files/DE10_NANO_SoC_GHRD.sta.summary
```

Confirm the generated RBF/SOF and software images exist:

- `build/ghrd/DE10_NANO_SoC_GHRD.rbf` (and `build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` for JTAG)
- `build/hps/ingrid-hps` (static `armv7-unknown-linux-musleabihf` CLI)
- `build/opensbi/fw_jump.bin` (OpenSBI v1.6 `platform/generic`, `0x8000_0000`)
- `build/generated/ingrid.dtb` (compiled from `PlatformMapConfig`, `0x801F_0000`)
- `build/kernel/kernel-opensbi.bin` (S-mode Zig kernel, `0x8020_0000`)

## 2. Stage Bitstream & Artifacts on the DE10-Nano HPS

Copy the built artifacts to the DE10-Nano HPS (preserving `/boot` backups per
[ddr-acceptance-runbook.md](ddr-acceptance-runbook.md)) and install the new RBF
into `/boot/soc_system.rbf` for U-Boot FPGA programming (or program
`build/ghrd/output_files/DE10_NANO_SoC_GHRD.sof` explicitly over JTAG via
`quartus_pgm`):

```sh
# On the host: copy artifacts to the DE10-Nano
scp build/hps/ingrid-hps \
    build/ghrd/DE10_NANO_SoC_GHRD.rbf \
    build/opensbi/fw_jump.bin \
    build/generated/ingrid.dtb \
    build/kernel/kernel-opensbi.bin \
    root@ingrid-de10:/root/opensbi-mvp/

# On the DE10-Nano HPS: install RBF into /boot (keep a rollback backup first!)
cd /root/opensbi-mvp
sudo install -m 0644 DE10_NANO_SoC_GHRD.rbf /boot/soc_system.rbf && sync && sudo reboot
# After reboot, release the RISC-V core from reset:
./ingrid-hps core release
```

## 3. Attach Fabric UART Console (or HPS Shared-BRAM Console)

Open the fabric UART (`115200 8N1`, Arduino D0 TX `PIN_AG13` / D2 RX
`PIN_AG10`) on the connected Raspberry Pi Zero (or USB-UART adapter) before
launching OpenSBI:

```sh
# Example on Pi Zero UART console
picocom -b 115200 /dev/serial0
```

Alternatively, when no external UART host is attached, `fdt_serial_ingrid.c`
also mirrors OpenSBI console TX/RX through an 832 B shared-BRAM ring
(`0x4400..0x473F` inside the reserved 1 KiB window `0x4400..0x47FF`, HPS
`ghrd-bram` UIO offset `0x4400`). Copy `platform/linux-rv64/hps_bram_console.py`
to the DE10-Nano and run it over `ssh -t de10nano` (pass
`--boot --dtb /root/opensbi-mvp/ingrid.dtb --payload /root/opensbi-mvp/kernel-opensbi.bin`
for the Zig kernel, since `--boot` defaults to the Linux `Image`/`ingrid-linux.dtb`
paths; press `Ctrl-]` to detach).

## 4. Launch Triple-Stage OpenSBI Boot from the HPS

Stage `fw_jump.bin` (`0x8000_0000`), `ingrid.dtb` (`0x801F_0000`), and
`kernel-opensbi.bin` (`0x8020_0000`) into the 64 MiB DDR3 carveout and release
the stage-0 bootloader with `BOOT_FLAG_OPENSBI`:

```sh
./ingrid-hps boot run \
  --mode opensbi \
  --opensbi /root/opensbi-mvp/fw_jump.bin \
  --dtb /root/opensbi-mvp/ingrid.dtb \
  --payload /root/opensbi-mvp/kernel-opensbi.bin
```

### Expected Fabric UART Output

On the Pi Zero UART console, confirm all three stages appear in order:

1. **OpenSBI v1.6 banner** via `fdt_serial_ingrid.c`:
   - `Platform Name               : Ingrid RV64IMACSU SoC (DE10-Nano)`
   - `Platform IPI Device         : ingrid_clint_ipi`
   - `Platform Timer Device       : ingrid_clint_timer @ 50000000Hz`
   - `Platform Console Device     : ingrid_uart`
   - `Platform Reboot Device      : ingrid_srst`
   - `Runtime SBI Version         : 2.0` (`time,rfnc,ipi,base,hsm,srst,pmu,dbcn,legacy`)
   - 5 of 8 PMP regions (`0x20200..0x202ff` CLINT M-only, `0x80000000..0x8003ffff` OpenSBI RX/RW M-only, `0x0c000000..0x0c3fffff` PLIC M+S/U, catch-all S/U RWX)
   - `Domain0 Next Address        : 0x0000000080200000`
   - `Domain0 Next Arg1           : 0x00000000801f0000`
   - `Domain0 Next Mode           : S-mode`
2. **Zig early `DBCN` banner & SBI v2.0 probe**:
   - `INGRID KERNEL OPENSBI S-MODE`
   - `SBI spec=2.0 impl_id=1 hart=0 dtb=0x801f0000 ext[dbcn=1 time=1 srst=1]`
3. **Dynamic FDT, PLIC Context 1, and OpenSBI `TIME` timer bring-up**:
   - `INFO(fdt): ram[0]=0x80000000..0x84000000 (64 MiB)` and OpenSBI `/reserved-memory` entries
   - `INFO(fdt): timebase=50000000Hz plic=0xc000000(ndev=4) uart=0x20100(irq=2) mbox=0x20000(irq=1)`
   - `INFO(plic): ... ctx=1 thresh=0 enabled_irqs=[1,2]`
   - `INFO(timer): opensbi_timer=ok wfi_wakes=...`
   - `INFO(boot): READY hart=0 ...`

## 5. Verify PLIC `SEIP` IRQs, IPC v2, and Repeatable Warm Reboot

With the S-mode kernel running:

1. **Direct S-mode PLIC `SEIP` UART RX (Source 2):** type a character (for
   example `Z`) in the Pi Zero UART terminal and verify the kernel logs
   `INFO(irq): uart rx=0x5a count=1`.
2. **Direct S-mode PLIC `SEIP` mailbox doorbell & IPC v2 (Source 1):** run an
   IPC smoke/echo check from the HPS:
   ```sh
   ./ingrid-hps ipc status
   ./ingrid-hps ipc smoke --echo "opensbi-board-ok"
   ```
3. **Repeatable warm reboot back into OpenSBI:** confirm `ingrid_bringup`
   drains all 6 low-bus barriers (including PLIC `PENDING`), resets peripherals
   via `soft_rst`, re-stages DDR3 cleanly, and re-boots OpenSBI + Zig kernel:
   ```sh
   ./ingrid-hps core reboot \
     --mode opensbi \
     --opensbi /root/opensbi-mvp/fw_jump.bin \
     --dtb /root/opensbi-mvp/ingrid.dtb \
     --payload /root/opensbi-mvp/kernel-opensbi.bin
   ```
   Verify `epoch` increments cleanly and a second
   `./ingrid-hps ipc smoke --echo "opensbi-board-reboot-ok"` succeeds after
   reboot. Note: `--mode opensbi` always requires re-staging `--opensbi`,
   `--dtb`, and `--payload` (`--no-stage` is intentionally rejected because
   upstream OpenSBI `fw_jump.bin` mutates `.data` boot-lottery globals and
   patches the DTB in place on first boot).

## 6. Post-Bring-Up Record

Once live board verification succeeds, record the observed Quartus 4-corner STA
table, ALM/M10K utilization, and captured Pi Zero UART + HPS CLI output in a new
immutable entry under `docs/history/bringup-log/` and link it from
`docs/history/changelog.md`.
