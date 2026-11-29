# Communication Design Project

This repository contains GNU Radio flowgraphs, SDR link-layer implementations,
simulations, tests, and demo applications developed for a communications design
project.

## Repository structure

```text
.
├── ANT/
│   ├── BPSK chat app/
│   └── multi nodal/
│       ├── Mesh Network/
│       └── hub/
├── bladeRF/
│   ├── FDD CSMA/
│   ├── two-way comm/
│   │   ├── BPSK/
│   │   └── QPSK/
│   └── tests/
│       ├── sIne wave/
│       └── simplex/
├── Simulation/
│   ├── ChaCha/
│   └── ZMQ/
├── LICENSE
└── README.md
```

### `ANT/`

Work for the ANT-SDR E200 hardware platform.

- **`BPSK chat app/`** — browser-based text and file chat built on a full-duplex
  BPSK link. It contains the GRC flowgraph, link/application layers, offline
  demo, browser UI sources, and tests.
- **`multi nodal/Mesh Network/`** — r6.x multi-node BPSK mesh implementation,
  including channel management, handshakes, encryption, radio gain control,
  browser UI support, simulation, and hardware-oriented documentation.
- **`multi nodal/hub/`** — central hub/daemon experiments and tests for mesh
  traffic, cryptography, PHY behavior, and ZMQ/GNU Radio integration.

### `bladeRF/`

Despite the directory name, most of the projects here use GNU Radio and
PlutoSDR/ANT-SDR compatible flowgraphs rather than a bladeRF-specific Python
API. Treat this directory as a collection of SDR communication experiments.

- **`FDD CSMA/`** — full-duplex BPSK chat and file transfer with a CSMA/CA
  shared-medium implementation, ZMQ simulation tools, and a browser UI.
- **`two-way comm/BPSK/`** — full-duplex BPSK point-to-point communication,
  including the link protocol and offline loss-channel tests.
- **`two-way comm/QPSK/`** — full-duplex QPSK chat/file implementation, GRC
  flowgraphs, embedded framing blocks, and PHY/link tests.
- **`tests/sIne wave/`** — sine-wave transmit and receive experiments.
- **`tests/simplex/`** — simplex receive/transmit and decode experiments.

### `Simulation/`

Small radio-independent or ZMQ-based experiments.

- `CDP_Final.grc` — final/combined GNU Radio design flowgraph.
- `ChaCha/` — cryptographic verification tests.
- `ZMQ/` — ZMQ-backed BPSK air/channel and benchmark programs.
- `arq_sender.py` and `test_sender.py` — ARQ sender and sender test experiments.

## Common file types

| Type | Purpose |
|---|---|
| `.grc` | GNU Radio Companion source flowgraph |
| `.py` | Python link, PHY, application, simulation, or test code |
| `.html`, `.css`, `.js` | Browser chat/interface sources |
| `README.md` | Project-specific setup and protocol documentation |

Most directories that contain a flowgraph also include a generated `.py` file.
Edit the `.grc` in GNU Radio Companion, then generate/regenerate the matching
`.py` file. Keep supporting modules in the same directory because many embedded
GNU Radio blocks locate Python helpers relative to their source directory.

## Getting started

Prerequisites vary by project. The general requirements are:

- GNU Radio 3.10 or a compatible installed build
- GNU Radio Companion
- Python 3
- SDR hardware and gr-iio/gr-uhd support when running a radio flowgraph
- ZMQ or ZeroMQ support for the simulation variants that use it

Start with a project README for hardware parameters and exact launch commands:

- [ANT BPSK chat app](ANT/BPSK%20chat%20app/README.md)
- [ANT mesh network](ANT/multi%20nodal/Mesh%20Network/README.md)
- [BPSK duplex link](bladeRF/two-way%20comm/BPSK/README.md)
- [QPSK duplex chat](bladeRF/two-way%20comm/QPSK/README.md)
- [FDD CSMA chat](bladeRF/FDD%20CSMA/README.md)

Many project directories include offline tests that do not require SDR hardware.
Run tests from the project directory, for example:

```bash
cd "bladeRF/two-way comm/BPSK"
python3 test_bpsk_link.py
```

## Choosing a project

- **Learn or demonstrate point-to-point BPSK:** start with
  `bladeRF/two-way comm/BPSK/`.
- **Compare BPSK and QPSK behavior:** use `bladeRF/two-way comm/BPSK/` and
  `bladeRF/two-way comm/QPSK/`.
- **Use a browser chat interface:** use `ANT/BPSK chat app/` or
  `bladeRF/FDD CSMA/`.
- **Experiment with shared-channel contention:** use `bladeRF/FDD CSMA/`.
- **Explore multi-node routing and mesh behavior:** use
  `ANT/multi nodal/Mesh Network/`.
- **Run without SDR hardware:** look for `*_offline_demo.py`,
  `test_*.py`, or `*_zmq*.py` in the relevant project.
