#!/usr/bin/env python3
# -*- coding: utf-8 -*-

#
# SPDX-License-Identifier: GPL-3.0
#
# GNU Radio Python Flow Graph
# Title: BPSK MAC Node (r7: hub-scheduled TDMA, Pluto FDD)
# Author: Rivija Pesara
# Description: r7 multi-node chat: hub/member MAC with ranging, election and relay over one FDD pair; DBPSK burst modem; end-to-end encryption
# GNU Radio version: 3.10.9.2

from PyQt5 import Qt
from gnuradio import qtgui
from PyQt5 import QtCore
from gnuradio import filter
from gnuradio.filter import firdes
from gnuradio import gr
from gnuradio.fft import window
import sys
import signal
from PyQt5 import Qt
from argparse import ArgumentParser
from gnuradio.eng_arg import eng_float, intx
from gnuradio import eng_notation
from gnuradio import iio
import bpsk_mac_pluto_node as node  # embedded python block
import sip



class bpsk_mac_pluto(gr.top_block, Qt.QWidget):

    def __init__(self, my_addr=1, role='auto', nickname='Node A', http_port=8088, f_down=905.2e6, f_up=910.2e6, uri='ip:192.168.1.10', security=1, keys_dir='keys', arq_window=128, cycle_ms=200, lead=2, preamble=8, rx_buffer=32768, tx_buffer=8192):
        gr.top_block.__init__(self, "BPSK MAC Node (r7: hub-scheduled TDMA, Pluto FDD)", catch_exceptions=False)
        Qt.QWidget.__init__(self)
        self.setWindowTitle("BPSK MAC Node (r7: hub-scheduled TDMA, Pluto FDD)")
        qtgui.util.check_set_qss()
        try:
            self.setWindowIcon(Qt.QIcon.fromTheme('gnuradio-grc'))
        except BaseException as exc:
            print(f"Qt GUI: Could not set Icon: {str(exc)}", file=sys.stderr)
        self.top_scroll_layout = Qt.QVBoxLayout()
        self.setLayout(self.top_scroll_layout)
        self.top_scroll = Qt.QScrollArea()
        self.top_scroll.setFrameStyle(Qt.QFrame.NoFrame)
        self.top_scroll_layout.addWidget(self.top_scroll)
        self.top_scroll.setWidgetResizable(True)
        self.top_widget = Qt.QWidget()
        self.top_scroll.setWidget(self.top_widget)
        self.top_layout = Qt.QVBoxLayout(self.top_widget)
        self.top_grid_layout = Qt.QGridLayout()
        self.top_layout.addLayout(self.top_grid_layout)

        self.settings = Qt.QSettings("GNU Radio", "bpsk_mac_pluto")

        try:
            geometry = self.settings.value("geometry")
            if geometry:
                self.restoreGeometry(geometry)
        except BaseException as exc:
            print(f"Qt GUI: Could not restore geometry: {str(exc)}", file=sys.stderr)

        ##################################################
        # Parameters
        ##################################################
        self.my_addr = my_addr
        self.role = role
        self.nickname = nickname
        self.http_port = http_port
        self.f_down = f_down
        self.f_up = f_up
        self.uri = uri
        self.security = security
        self.keys_dir = keys_dir
        self.arq_window = arq_window
        self.cycle_ms = cycle_ms
        self.lead = lead
        self.preamble = preamble
        self.rx_buffer = rx_buffer
        self.tx_buffer = tx_buffer

        ##################################################
        # Variables
        ##################################################
        self.tx_atten = tx_atten = 20
        self.sps = sps = 4
        self.samp_rate = samp_rate = 1000000
        self.rx_gain = rx_gain = 45

        ##################################################
        # Blocks
        ##################################################

        self._tx_atten_range = qtgui.Range(0, 89, 1, 20, 200)
        self._tx_atten_win = qtgui.RangeWidget(self._tx_atten_range, self.set_tx_atten, "Tx Attenuation (dB)", "counter_slider", float, QtCore.Qt.Horizontal)
        self.top_layout.addWidget(self._tx_atten_win)
        self._rx_gain_range = qtgui.Range(0, 73, 1, 45, 200)
        self._rx_gain_win = qtgui.RangeWidget(self._rx_gain_range, self.set_rx_gain, "Rx Gain (dB)", "counter_slider", float, QtCore.Qt.Horizontal)
        self.top_layout.addWidget(self._rx_gain_win)
        self.iio_pluto_source_0 = iio.fmcomms2_source_fc32(uri if uri else iio.get_pluto_uri(), [True, True], rx_buffer)
        self.iio_pluto_source_0.set_len_tag_key('')
        self.iio_pluto_source_0.set_frequency((int)(f_down))
        self.iio_pluto_source_0.set_samplerate(samp_rate)
        self.iio_pluto_source_0.set_gain_mode(0, 'manual')
        self.iio_pluto_source_0.set_gain(0, rx_gain)
        self.iio_pluto_source_0.set_quadrature(True)
        self.iio_pluto_source_0.set_rfdc(True)
        self.iio_pluto_source_0.set_bbdc(True)
        self.iio_pluto_source_0.set_filter_params('Auto', '', 0, 0)
        self.iio_pluto_sink_0 = iio.fmcomms2_sink_fc32(uri if uri else iio.get_pluto_uri(), [True, True], tx_buffer, False)
        self.iio_pluto_sink_0.set_len_tag_key('')
        self.iio_pluto_sink_0.set_bandwidth(1000000)
        self.iio_pluto_sink_0.set_frequency((int)(f_up))
        self.iio_pluto_sink_0.set_samplerate(samp_rate)
        self.iio_pluto_sink_0.set_attenuation(0, tx_atten)
        self.iio_pluto_sink_0.set_filter_params('Auto', '', 0, 0)
        self.qtgui_time_sink_tx = qtgui.time_sink_c(
            1024, #size
            samp_rate, #samp_rate
            "Transmit waveform (continuous = hub, bursts = member)", #name
            1, #number of inputs
            None # parent
        )
        self.qtgui_time_sink_tx.set_update_time(0.10)
        self.qtgui_time_sink_tx.set_y_axis(-1, 1)

        self.qtgui_time_sink_tx.set_y_label('Amplitude', "")

        self.qtgui_time_sink_tx.enable_tags(True)
        self.qtgui_time_sink_tx.set_trigger_mode(qtgui.TRIG_MODE_FREE, qtgui.TRIG_SLOPE_POS, 0.0, 0, 0, "")
        self.qtgui_time_sink_tx.enable_autoscale(False)
        self.qtgui_time_sink_tx.enable_grid(True)
        self.qtgui_time_sink_tx.enable_axis_labels(True)
        self.qtgui_time_sink_tx.enable_control_panel(False)
        self.qtgui_time_sink_tx.enable_stem_plot(False)


        labels = ['Real', 'Imag', 'Signal 3', 'Signal 4', 'Signal 5',
            'Signal 6', 'Signal 7', 'Signal 8', 'Signal 9', 'Signal 10']
        widths = [1, 1, 1, 1, 1,
            1, 1, 1, 1, 1]
        colors = ['blue', 'red', 'green', 'black', 'cyan',
            'magenta', 'yellow', 'dark red', 'dark green', 'dark blue']
        alphas = [1.0, 1.0, 1.0, 1.0, 1.0,
            1.0, 1.0, 1.0, 1.0, 1.0]
        styles = [1, 1, 1, 1, 1,
            1, 1, 1, 1, 1]
        markers = [-1, -1, -1, -1, -1,
            -1, -1, -1, -1, -1]


        for i in range(2):
            if len(labels[i]) == 0:
                if (i % 2 == 0):
                    self.qtgui_time_sink_tx.set_line_label(i, "Re{{Data {0}}}".format(i/2))
                else:
                    self.qtgui_time_sink_tx.set_line_label(i, "Im{{Data {0}}}".format(i/2))
            else:
                self.qtgui_time_sink_tx.set_line_label(i, labels[i])
            self.qtgui_time_sink_tx.set_line_width(i, widths[i])
            self.qtgui_time_sink_tx.set_line_color(i, colors[i])
            self.qtgui_time_sink_tx.set_line_style(i, styles[i])
            self.qtgui_time_sink_tx.set_line_marker(i, markers[i])
            self.qtgui_time_sink_tx.set_line_alpha(i, alphas[i])

        self._qtgui_time_sink_tx_win = sip.wrapinstance(self.qtgui_time_sink_tx.qwidget(), Qt.QWidget)
        self.top_grid_layout.addWidget(self._qtgui_time_sink_tx_win, 1, 1, 2, 1)
        for r in range(1, 3):
            self.top_grid_layout.setRowStretch(r, 1)
        for c in range(1, 2):
            self.top_grid_layout.setColumnStretch(c, 1)
        self.qtgui_time_sink_rx = qtgui.time_sink_c(
            4096, #size
            samp_rate, #samp_rate
            "Received, after the matched filter", #name
            1, #number of inputs
            None # parent
        )
        self.qtgui_time_sink_rx.set_update_time(0.1)
        self.qtgui_time_sink_rx.set_y_axis(-1.5, 1.5)

        self.qtgui_time_sink_rx.set_y_label('Amplitude', "")

        self.qtgui_time_sink_rx.enable_tags(True)
        self.qtgui_time_sink_rx.set_trigger_mode(qtgui.TRIG_MODE_AUTO, qtgui.TRIG_SLOPE_POS, 0.01, 0, 0, "")
        self.qtgui_time_sink_rx.enable_autoscale(False)
        self.qtgui_time_sink_rx.enable_grid(True)
        self.qtgui_time_sink_rx.enable_axis_labels(True)
        self.qtgui_time_sink_rx.enable_control_panel(False)
        self.qtgui_time_sink_rx.enable_stem_plot(False)


        labels = ['Real', 'Imag', 'Signal 3', 'Signal 4', 'Signal 5',
            'Signal 6', 'Signal 7', 'Signal 8', 'Signal 9', 'Signal 10']
        widths = [1, 1, 1, 1, 1,
            1, 1, 1, 1, 1]
        colors = ['blue', 'red', 'green', 'black', 'cyan',
            'magenta', 'yellow', 'dark red', 'dark green', 'dark blue']
        alphas = [1.0, 1.0, 1.0, 1.0, 1.0,
            1.0, 1.0, 1.0, 1.0, 1.0]
        styles = [1, 3, 1, 1, 1,
            1, 1, 1, 1, 1]
        markers = [-1, -1, -1, -1, -1,
            -1, -1, -1, -1, -1]


        for i in range(2):
            if len(labels[i]) == 0:
                if (i % 2 == 0):
                    self.qtgui_time_sink_rx.set_line_label(i, "Re{{Data {0}}}".format(i/2))
                else:
                    self.qtgui_time_sink_rx.set_line_label(i, "Im{{Data {0}}}".format(i/2))
            else:
                self.qtgui_time_sink_rx.set_line_label(i, labels[i])
            self.qtgui_time_sink_rx.set_line_width(i, widths[i])
            self.qtgui_time_sink_rx.set_line_color(i, colors[i])
            self.qtgui_time_sink_rx.set_line_style(i, styles[i])
            self.qtgui_time_sink_rx.set_line_marker(i, markers[i])
            self.qtgui_time_sink_rx.set_line_alpha(i, alphas[i])

        self._qtgui_time_sink_rx_win = sip.wrapinstance(self.qtgui_time_sink_rx.qwidget(), Qt.QWidget)
        self.top_grid_layout.addWidget(self._qtgui_time_sink_rx_win, 3, 0, 2, 2)
        for r in range(3, 5):
            self.top_grid_layout.setRowStretch(r, 1)
        for c in range(0, 2):
            self.top_grid_layout.setColumnStretch(c, 1)
        self.qtgui_freq_sink_x_0 = qtgui.freq_sink_c(
            1024, #size
            window.WIN_BLACKMAN_hARRIS, #wintype
            f_down, #fc
            samp_rate, #bw
            "RX spectrum (center = downlink; swaps if this node becomes hub)", #name
            1,
            None # parent
        )
        self.qtgui_freq_sink_x_0.set_update_time(0.10)
        self.qtgui_freq_sink_x_0.set_y_axis((-120), 0)
        self.qtgui_freq_sink_x_0.set_y_label('Relative Gain', 'dB')
        self.qtgui_freq_sink_x_0.set_trigger_mode(qtgui.TRIG_MODE_FREE, 0.0, 0, "")
        self.qtgui_freq_sink_x_0.enable_autoscale(False)
        self.qtgui_freq_sink_x_0.enable_grid(True)
        self.qtgui_freq_sink_x_0.set_fft_average(0.2)
        self.qtgui_freq_sink_x_0.enable_axis_labels(True)
        self.qtgui_freq_sink_x_0.enable_control_panel(False)
        self.qtgui_freq_sink_x_0.set_fft_window_normalized(False)



        labels = ['', '', '', '', '',
            '', '', '', '', '']
        widths = [1, 1, 1, 1, 1,
            1, 1, 1, 1, 1]
        colors = ["blue", "red", "green", "black", "cyan",
            "magenta", "yellow", "dark red", "dark green", "dark blue"]
        alphas = [1.0, 1.0, 1.0, 1.0, 1.0,
            1.0, 1.0, 1.0, 1.0, 1.0]

        for i in range(1):
            if len(labels[i]) == 0:
                self.qtgui_freq_sink_x_0.set_line_label(i, "Data {0}".format(i))
            else:
                self.qtgui_freq_sink_x_0.set_line_label(i, labels[i])
            self.qtgui_freq_sink_x_0.set_line_width(i, widths[i])
            self.qtgui_freq_sink_x_0.set_line_color(i, colors[i])
            self.qtgui_freq_sink_x_0.set_line_alpha(i, alphas[i])

        self._qtgui_freq_sink_x_0_win = sip.wrapinstance(self.qtgui_freq_sink_x_0.qwidget(), Qt.QWidget)
        self.top_grid_layout.addWidget(self._qtgui_freq_sink_x_0_win, 1, 0, 2, 1)
        for r in range(1, 3):
            self.top_grid_layout.setRowStretch(r, 1)
        for c in range(0, 1):
            self.top_grid_layout.setColumnStretch(c, 1)
        self.qtgui_edit_box_msg_0 = qtgui.edit_box_msg(qtgui.STRING, "", "Console (chat lives in the browser; /peers /mac /stats /help)", False, True, "", None)
        self._qtgui_edit_box_msg_0_win = sip.wrapinstance(self.qtgui_edit_box_msg_0.qwidget(), Qt.QWidget)
        self.top_grid_layout.addWidget(self._qtgui_edit_box_msg_0_win, 0, 0, 1, 2)
        for r in range(0, 1):
            self.top_grid_layout.setRowStretch(r, 1)
        for c in range(0, 2):
            self.top_grid_layout.setColumnStretch(c, 1)
        self.node = node.blk(my_addr=my_addr, role=role, nickname=nickname, http_port=http_port, open_ui=True, f_down=f_down, f_up=f_up, security=security, keys_dir=keys_dir, rx_dir=".", rx_buffer=rx_buffer, tx_buffer=tx_buffer, cycle_ms=cycle_ms, lead=lead, preamble=preamble, arq_window=arq_window, frag_size=256, samp_rate=samp_rate, retune=lambda tx_hz, rx_hz: (self.iio_pluto_sink_0.set_frequency(int(tx_hz)), self.iio_pluto_source_0.set_frequency(int(rx_hz))))
        self.filter_fft_rrc_filter_0 = filter.fft_filter_ccc(1, firdes.root_raised_cosine(1, samp_rate, (samp_rate/sps), 0.35, (11*sps)), 1)


        ##################################################
        # Connections
        ##################################################
        self.msg_connect((self.qtgui_edit_box_msg_0, 'msg'), (self.node, 'chat_in'))
        self.connect((self.filter_fft_rrc_filter_0, 0), (self.node, 0))
        self.connect((self.filter_fft_rrc_filter_0, 0), (self.qtgui_time_sink_rx, 0))
        self.connect((self.iio_pluto_source_0, 0), (self.filter_fft_rrc_filter_0, 0))
        self.connect((self.iio_pluto_source_0, 0), (self.qtgui_freq_sink_x_0, 0))
        self.connect((self.node, 0), (self.iio_pluto_sink_0, 0))
        self.connect((self.node, 0), (self.qtgui_time_sink_tx, 0))


    def closeEvent(self, event):
        self.settings = Qt.QSettings("GNU Radio", "bpsk_mac_pluto")
        self.settings.setValue("geometry", self.saveGeometry())
        self.stop()
        self.wait()

        event.accept()

    def get_my_addr(self):
        return self.my_addr

    def set_my_addr(self, my_addr):
        self.my_addr = my_addr

    def get_role(self):
        return self.role

    def set_role(self, role):
        self.role = role

    def get_nickname(self):
        return self.nickname

    def set_nickname(self, nickname):
        self.nickname = nickname

    def get_http_port(self):
        return self.http_port

    def set_http_port(self, http_port):
        self.http_port = http_port
        self.node.http_port = self.http_port

    def get_f_down(self):
        return self.f_down

    def set_f_down(self, f_down):
        self.f_down = f_down
        self.iio_pluto_source_0.set_frequency((int)(self.f_down))
        self.qtgui_freq_sink_x_0.set_frequency_range(self.f_down, self.samp_rate)

    def get_f_up(self):
        return self.f_up

    def set_f_up(self, f_up):
        self.f_up = f_up
        self.iio_pluto_sink_0.set_frequency((int)(self.f_up))

    def get_uri(self):
        return self.uri

    def set_uri(self, uri):
        self.uri = uri

    def get_security(self):
        return self.security

    def set_security(self, security):
        self.security = security

    def get_keys_dir(self):
        return self.keys_dir

    def set_keys_dir(self, keys_dir):
        self.keys_dir = keys_dir

    def get_arq_window(self):
        return self.arq_window

    def set_arq_window(self, arq_window):
        self.arq_window = arq_window

    def get_cycle_ms(self):
        return self.cycle_ms

    def set_cycle_ms(self, cycle_ms):
        self.cycle_ms = cycle_ms

    def get_lead(self):
        return self.lead

    def set_lead(self, lead):
        self.lead = lead

    def get_preamble(self):
        return self.preamble

    def set_preamble(self, preamble):
        self.preamble = preamble

    def get_rx_buffer(self):
        return self.rx_buffer

    def set_rx_buffer(self, rx_buffer):
        self.rx_buffer = rx_buffer

    def get_tx_buffer(self):
        return self.tx_buffer

    def set_tx_buffer(self, tx_buffer):
        self.tx_buffer = tx_buffer

    def get_tx_atten(self):
        return self.tx_atten

    def set_tx_atten(self, tx_atten):
        self.tx_atten = tx_atten
        self.iio_pluto_sink_0.set_attenuation(0,self.tx_atten)

    def get_sps(self):
        return self.sps

    def set_sps(self, sps):
        self.sps = sps
        self.filter_fft_rrc_filter_0.set_taps(firdes.root_raised_cosine(1, self.samp_rate, (self.samp_rate/self.sps), 0.35, (11*self.sps)))

    def get_samp_rate(self):
        return self.samp_rate

    def set_samp_rate(self, samp_rate):
        self.samp_rate = samp_rate
        self.iio_pluto_source_0.set_samplerate(self.samp_rate)
        self.filter_fft_rrc_filter_0.set_taps(firdes.root_raised_cosine(1, self.samp_rate, (self.samp_rate/self.sps), 0.35, (11*self.sps)))
        self.iio_pluto_sink_0.set_samplerate(self.samp_rate)
        self.qtgui_freq_sink_x_0.set_frequency_range(self.f_down, self.samp_rate)
        self.qtgui_time_sink_tx.set_samp_rate(self.samp_rate)
        self.qtgui_time_sink_rx.set_samp_rate(self.samp_rate)

    def get_rx_gain(self):
        return self.rx_gain

    def set_rx_gain(self, rx_gain):
        self.rx_gain = rx_gain
        self.iio_pluto_source_0.set_gain(0, self.rx_gain)



def argument_parser():
    description = 'r7 multi-node chat: hub/member MAC with ranging, election and relay over one FDD pair; DBPSK burst modem; end-to-end encryption'
    parser = ArgumentParser(description=description)
    parser.add_argument(
        "--my-addr", dest="my_addr", type=intx, default=1,
        help="Set My address (1-254) [default=%(default)r]")
    parser.add_argument(
        "--role", dest="role", type=str, default='auto',
        help="Set Role (auto/hub/member) [default=%(default)r]")
    parser.add_argument(
        "--nickname", dest="nickname", type=str, default='Node A',
        help="Set Chat nickname [default=%(default)r]")
    parser.add_argument(
        "--http-port", dest="http_port", type=intx, default=8088,
        help="Set Chat UI port [default=%(default)r]")
    parser.add_argument(
        "--f-down", dest="f_down", type=eng_float, default=eng_notation.num_to_str(float(905.2e6)),
        help="Set Downlink: hub TX (Hz) [default=%(default)r]")
    parser.add_argument(
        "--f-up", dest="f_up", type=eng_float, default=eng_notation.num_to_str(float(910.2e6)),
        help="Set Uplink: member TX (Hz) [default=%(default)r]")
    parser.add_argument(
        "--uri", dest="uri", type=str, default='ip:192.168.1.10',
        help="Set Pluto URI [default=%(default)r]")
    parser.add_argument(
        "--security", dest="security", type=intx, default=1,
        help="Set Encryption (1/0) [default=%(default)r]")
    parser.add_argument(
        "--keys-dir", dest="keys_dir", type=str, default='keys',
        help="Set Key directory [default=%(default)r]")
    parser.add_argument(
        "--arq-window", dest="arq_window", type=intx, default=128,
        help="Set ARQ window (frames) [default=%(default)r]")
    parser.add_argument(
        "--cycle-ms", dest="cycle_ms", type=intx, default=200,
        help="Set MAC cycle (ms) [default=%(default)r]")
    parser.add_argument(
        "--lead", dest="lead", type=intx, default=2,
        help="Set MAP lead (cycles) [default=%(default)r]")
    parser.add_argument(
        "--preamble", dest="preamble", type=intx, default=8,
        help="Set Uplink burst preamble (bytes) [default=%(default)r]")
    parser.add_argument(
        "--rx-buffer", dest="rx_buffer", type=intx, default=32768,
        help="Set Pluto RX buffer (samples) [default=%(default)r]")
    parser.add_argument(
        "--tx-buffer", dest="tx_buffer", type=intx, default=8192,
        help="Set Pluto TX buffer (samples) [default=%(default)r]")
    return parser


def main(top_block_cls=bpsk_mac_pluto, options=None):
    if options is None:
        options = argument_parser().parse_args()

    qapp = Qt.QApplication(sys.argv)

    tb = top_block_cls(my_addr=options.my_addr, role=options.role, nickname=options.nickname, http_port=options.http_port, f_down=options.f_down, f_up=options.f_up, uri=options.uri, security=options.security, keys_dir=options.keys_dir, arq_window=options.arq_window, cycle_ms=options.cycle_ms, lead=options.lead, preamble=options.preamble, rx_buffer=options.rx_buffer, tx_buffer=options.tx_buffer)

    tb.start()

    tb.show()

    def sig_handler(sig=None, frame=None):
        tb.stop()
        tb.wait()

        Qt.QApplication.quit()

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    timer = Qt.QTimer()
    timer.start(500)
    timer.timeout.connect(lambda: None)

    qapp.exec_()

if __name__ == '__main__':
    main()
