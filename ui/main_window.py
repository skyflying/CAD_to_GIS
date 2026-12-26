# dxf2gis_gui/ui/main_window.py
from __future__ import annotations
import os
import pathlib
import time
import json
import shutil
from typing import List, Optional, Set, Dict, Tuple, Any

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QFileDialog, QMessageBox,
    QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QListWidget, QListWidgetItem,
    QLineEdit, QGroupBox, QCheckBox, QComboBox, QProgressBar, QDoubleSpinBox,
    QPlainTextEdit
)
from PySide6.QtGui import QTextCursor

from services.conversion_service import precise_convert, write_outputs, read_dxf

# DWG support: ODA -> LibreDWG -> GDAL CAD driver (R2000) -> guidance
from services import dwg_support as dwg

# Map widget (Leaflet in QWebEngine)
from ui.map_view import MapView


# -------- Fast layer scan (ezdxf only) --------
def _ogr_dxf_layers(path: str) -> List[str]:
    from osgeo import ogr
    from services.conversion_service import _dxf_encoding_hint, _gdal_config
    enc = _dxf_encoding_hint(path)
    names: Set[str] = set()
    with _gdal_config({"DXF_ENCODING": enc} if enc else {}):
        ds = ogr.Open(path, 0)
        if ds is None:
            raise RuntimeError(f"Cannot open DXF: {path}")
        lyr = ds.GetLayerByName("entities") or ds.GetLayer(0)
        for f in lyr:
            names.add(f.GetField("Layer") or "0")
        ds = None
    return sorted(names)


def fast_scan_layers(dxf_paths: List[str]) -> List[str]:
    """Layers used in modelspace + layers used inside referenced blocks (nested too).
    Each block definition is scanned once (the old version expanded every INSERT,
    capped at 20 children, and missed nested blocks)."""
    layers: Set[str] = set()
    for path in dxf_paths:
        if path.lower().endswith(".dwg"):          # read directly by GDAL CAD driver
            layers.update(dwg.gdal_cad_layers(path))
            continue
        try:
            import ezdxf  # noqa: F401  (ezdxf available? else use GDAL)
        except ImportError:                       # no ezdxf → list layers with GDAL/OGR
            layers.update(_ogr_dxf_layers(path))
            continue
        doc = read_dxf(path)
        todo: List[str] = []
        for e in doc.modelspace():
            layers.add(getattr(e.dxf, "layer", "0") or "0")
            if e.dxftype() == "INSERT":
                todo.append(e.dxf.name)
        seen: Set[str] = set()
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            blk = doc.blocks.get(name)
            if blk is None:
                continue
            for se in blk:
                if se.dxftype() in ("ATTDEF",):
                    continue
                sl = getattr(se.dxf, "layer", "0") or "0"
                if sl != "0":          # layer-0 children inherit the INSERT's layer
                    layers.add(sl)
                if se.dxftype() == "INSERT":
                    todo.append(se.dxf.name)
    return sorted(layers)


# -------- Simple QThread subclass to run a function --------
class TaskThread(QThread):
    # NOTE: must NOT be called "finished" -- that would shadow QThread.finished,
    # which Qt emits (with no args) when run() returns. The old code therefore
    # ran the callback twice and called deleteLater() on a still-running thread.
    result_ready = Signal(object)
    error = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self):
        try:
            res = self._fn()
            self.result_ready.emit(res)
        except Exception as ex:
            import traceback
            tb = traceback.format_exc()
            self.error.emit(f"{ex}\n--- TRACEBACK ---\n{tb}")


# -------- helpers for bbox from GeoJSON dict --------
def _minmax_bbox_of_coords(coords: Any, cur: Optional[Tuple[float,float,float,float]]) -> Tuple[float,float,float,float]:
    # coords is nested lists of [lon,lat,(z)]
    s, w, n, e = cur if cur else (  90.0,  180.0, -90.0, -180.0)
    if isinstance(coords, (list, tuple)):
        if len(coords) >= 2 and isinstance(coords[0], (int,float)) and isinstance(coords[1], (int,float)):
            lon = float(coords[0]); lat = float(coords[1])
            if lat < s: s = lat
            if lat > n: n = lat
            if lon < w: w = lon
            if lon > e: e = lon
        else:
            for c in coords:
                s, w, n, e = _minmax_bbox_of_coords(c, (s,w,n,e))
    return (s, w, n, e)

def compute_geojson_dict_bbox(layers: Dict[str, Any]) -> Optional[Tuple[float,float,float,float]]:
    bbox: Optional[Tuple[float,float,float,float]] = None
    for _name, fc in layers.items():
        if not isinstance(fc, dict):
            continue
        feats = fc.get("features") or []
        for f in feats:
            geom = (f or {}).get("geometry") or {}
            coords = geom.get("coordinates")
            if coords is None:
                continue
            bbox = _minmax_bbox_of_coords(coords, bbox)
    return bbox

def compute_geojson_bbox_for_selection(layers: Dict[str, Any], selected_layer_names: Optional[List[str]]) -> Optional[Tuple[float,float,float,float]]:
    """selected_layer_names are raw layer names (without ' (GEOM)').
       We include any payload key that startswith '<name> (' """
    if not layers:
        return None
    if not selected_layer_names:
        return compute_geojson_dict_bbox(layers)
    keys: List[str] = []
    sel_set = set(selected_layer_names)
    for key in layers.keys():
        base = key.rsplit(" (", 1)[0]   # layer names may themselves contain " ("
        if base in sel_set:
            keys.append(key)
    subset = {k: layers[k] for k in keys}
    return compute_geojson_dict_bbox(subset)


def validate_epsg(text: str, label: str, allow_empty: bool) -> Optional[int]:
    """Return a valid EPSG code (int) or None if empty and allowed; raise ValueError otherwise.
    Invalid input used to fall back silently to 3826 / "no reprojection"."""
    t = (text or "").strip().upper().replace("EPSG:", "")
    if not t:
        if allow_empty:
            return None
        raise ValueError(f"{label} is empty.")
    if not t.isdigit():
        raise ValueError(f"{label} must be a number, e.g. 3826 (TWD97 / TM2) or 4326 (WGS 84). Got: {text!r}")
    code = int(t)
    try:
        from pyproj import CRS
        CRS.from_epsg(code)
    except Exception:
        raise ValueError(f"{label}: EPSG:{code} is not a known coordinate reference system.")
    return code


# -------- Main Window (DXF-first; optional DWG via external converter) --------
class MainWindow(QMainWindow):
    sig_percent = Signal(int)   # download progress from worker thread -> progress bar
    sig_log = Signal(str)       # engine progress messages from worker thread -> log panel

    def __init__(self):
        super().__init__()
        self.setWindowTitle("DXF → GIS Converter (PySide6 + Leaflet)")
        self.resize(1280, 780)

        self._files: List[str] = []
        self._busy: bool = False
        self._temp_files: List[str] = []  # track temp DXFs generated from DWG
        self._threads: List[QThread] = []  # keep references to running threads
        self._last_map_payload: Dict[str, Any] = {}  # store last shown GeoJSON dict
        self._issues: List[str] = []                 # warnings/errors of the running task


        root = QWidget(self)
        self.setCentralWidget(root)
        main = QHBoxLayout(root)

        # ===== Left: controls + layers =====
        left = QVBoxLayout()
        main.addLayout(left, 3)

        # --- File group ---
        fileBox = QGroupBox("Files")
        fileL = QVBoxLayout(fileBox)

        # Input CAD
        fileRow = QHBoxLayout()
        self.inPath = QLineEdit()
        self.btnPick = QPushButton("Browse CAD…")
        self.btnPick.clicked.connect(self.on_pick)
        fileRow.addWidget(QLabel("Input (DXF/DWG):"))
        fileRow.addWidget(self.inPath, 1)
        fileRow.addWidget(self.btnPick)
        fileL.addLayout(fileRow)

        # Output folder / file
        outRow = QHBoxLayout()
        self.outPath = QLineEdit()
        self.btnOut = QPushButton("Choose Output…")
        self.btnOut.clicked.connect(self.on_pick_out)
        outRow.addWidget(QLabel("Output:"))
        outRow.addWidget(self.outPath, 1)
        outRow.addWidget(self.btnOut)
        fileL.addLayout(outRow)

        # Parameters (row 1)
        parmRow1 = QHBoxLayout()
        self.srcEpsg = QLineEdit("3826")
        self.tgtEpsg = QLineEdit("3826")
        self.cmbDriver = QComboBox()
        self.cmbDriver.addItems(["ESRI Shapefile", "GPKG"])
        self.chkOverwrite = QCheckBox("Overwrite existing")
        parmRow1.addWidget(QLabel("Source EPSG:"))
        parmRow1.addWidget(self.srcEpsg)
        parmRow1.addWidget(QLabel("Target EPSG:"))
        parmRow1.addWidget(self.tgtEpsg)
        parmRow1.addWidget(QLabel("Driver:"))
        parmRow1.addWidget(self.cmbDriver)
        parmRow1.addWidget(self.chkOverwrite)
        fileL.addLayout(parmRow1)

        # Parameters (row 2)
        parmRow2 = QHBoxLayout()
        self.chkKeepBlocks = QCheckBox("Keep blocks (merge per INSERT)")
        self.chkKeepBlocks.setChecked(True)
        parmRow2.addWidget(self.chkKeepBlocks)

        parmRow2.addSpacing(12)
        parmRow2.addWidget(QLabel("Line-merge tolerance (m):"))
        self.spinMergeTol = QDoubleSpinBox()
        self.spinMergeTol.setDecimals(3)
        self.spinMergeTol.setRange(0.0, 1000.0)
        self.spinMergeTol.setSingleStep(0.1)
        self.spinMergeTol.setValue(0.2)
        parmRow2.addWidget(self.spinMergeTol)

        parmRow2.addStretch(1)
        fileL.addLayout(parmRow2)

        # Output layout (row 3): one layer per CAD layer+geometry, or one per geometry type
        parmRow3 = QHBoxLayout()
        self.chkSingle = QCheckBox("Single layer per geometry type (points / lines / polygons) — "
                                   "CAD layer stored in attribute 'cad_layer'")
        self.chkSingle.setChecked(False)
        parmRow3.addWidget(self.chkSingle)
        parmRow3.addStretch(1)
        fileL.addLayout(parmRow3)

        # DWG reader row: status + tools (ODA path / LibreDWG download / re-detect)
        dwgRow = QHBoxLayout()
        dwgRow.addWidget(QLabel("DWG reader:"))
        self.lblDwg = QLabel()
        dwgRow.addWidget(self.lblDwg, 1)
        self.btnSetOda = QPushButton("Set ODA path…")
        self.btnSetLibre = QPushButton("Set dwg2dxf path…")
        self.btnGetLibre = QPushButton("Download LibreDWG")
        self.btnOdaPage = QPushButton("ODA download page")
        self.btnRedetect = QPushButton("Re-detect")
        self.btnSetOda.clicked.connect(self.on_set_oda)
        self.btnSetLibre.clicked.connect(self.on_set_libredwg)
        self.btnGetLibre.clicked.connect(lambda: self.on_download_libredwg())
        self.btnOdaPage.clicked.connect(lambda: dwg.open_url(dwg.ODA_DOWNLOAD_URL))
        self.btnRedetect.clicked.connect(self.refresh_dwg_status)
        for b in (self.btnSetOda, self.btnSetLibre, self.btnGetLibre, self.btnOdaPage, self.btnRedetect):
            dwgRow.addWidget(b)
        fileL.addLayout(dwgRow)

        left.addWidget(fileBox)

        # --- Layers group ---
        layerBox = QGroupBox("Layers")
        layerL = QVBoxLayout(layerBox)

        selRow = QHBoxLayout()
        self.btnSelAll = QPushButton("Select All")
        self.btnClear = QPushButton("Clear")
        self.btnSelAll.clicked.connect(self.on_select_all_layers)
        self.btnClear.clicked.connect(self.on_clear_layers)
        selRow.addWidget(QLabel("Choose layers to export:"))
        selRow.addStretch(1)
        selRow.addWidget(self.btnSelAll)
        selRow.addWidget(self.btnClear)
        layerL.addLayout(selRow)

        self.lstLayers = QListWidget()
        self.lstLayers.setSelectionMode(QListWidget.ExtendedSelection)
        layerL.addWidget(self.lstLayers, 1)
        left.addWidget(layerBox, 3)

        # --- Actions (Analyze, Show in Map, Zoom to selection, Convert) ---
        opsRow = QHBoxLayout()
        self.btnAnalyze = QPushButton("Analyze Layers")
        self.btnShowMap = QPushButton("Show in Map")
        self.btnZoomSel = QPushButton("Zoom to selection")
        self.btnConvert = QPushButton("Convert")
        self.btnAnalyze.clicked.connect(self.do_analyze)
        self.btnShowMap.clicked.connect(self.do_show_in_map)
        self.btnZoomSel.clicked.connect(self.do_zoom_selection)
        self.btnConvert.clicked.connect(self.do_convert)
        opsRow.addWidget(self.btnAnalyze)
        opsRow.addWidget(self.btnShowMap)
        opsRow.addWidget(self.btnZoomSel)
        opsRow.addWidget(self.btnConvert)
        left.addLayout(opsRow)

        # --- Progress ---
        prgRow = QHBoxLayout()
        self.prog = QProgressBar()
        self.prog.setRange(0, 0)       # busy indicator
        self.prog.setVisible(False)
        prgRow.addWidget(self.prog)
        left.addLayout(prgRow)

        # --- Log ---
        logBox = QGroupBox("Log")
        logL = QVBoxLayout(logBox)
        self.txtLog = QPlainTextEdit()
        self.txtLog.setReadOnly(True)
        self.txtLog.setMaximumBlockCount(5000)
        logL.addWidget(self.txtLog)
        clrRow = QHBoxLayout()
        clrRow.addStretch(1)
        btnClrLog = QPushButton("Clear log")
        btnClrLog.clicked.connect(self.txtLog.clear)
        clrRow.addWidget(btnClrLog)
        logL.addLayout(clrRow)
        left.addWidget(logBox, 2)

        # ===== Right: map (Leaflet) =====
        self.map = MapView(self)
        main.addWidget(self.map, 5)
        self.map.load_empty()

        self.sig_percent.connect(self._on_percent)
        self.sig_log.connect(self.log)
        self.refresh_dwg_status()

    # -------- thread helper --------
    def _run_in_thread(self, fn, on_finished, on_error):
        th = TaskThread(fn)
        self._threads.append(th)
        def _fin(res):
            on_finished(th, res)
        def _err(msg):
            on_error(th, msg)
        def _cleanup():
            # only release the thread after run() has really returned
            # (deleteLater() from the result callback -> "QThread: Destroyed while
            # thread is still running" crash)
            if th in self._threads:
                self._threads.remove(th)
            th.deleteLater()
        th.result_ready.connect(_fin)
        th.error.connect(_err)
        th.finished.connect(_cleanup)
        th.start()
        return th

    # -------- helpers --------
    def _set_busy(self, busy: bool):
        self._busy = busy
        self.prog.setVisible(busy)
        if not busy:
            self.prog.setRange(0, 0)       # back to "busy" style for the next task
        for w in (self.btnAnalyze, self.btnConvert, self.btnPick, self.btnOut,
                  self.btnSelAll, self.btnClear, self.btnShowMap, self.btnZoomSel,
                  self.btnSetOda, self.btnSetLibre, self.btnGetLibre, self.btnRedetect):
            w.setEnabled(not busy)
        if not busy:
            self.btnGetLibre.setEnabled(dwg.libredwg_download_supported())

    def _on_percent(self, pct: int):
        self.prog.setRange(0, 100)
        self.prog.setValue(pct)

    # -------- log --------
    _ISSUE_TAGS = ("[warn", "[error", "[write:warn", "[write:error", "[write:skip", "[ogr:warn",
                   "[ogr:error", "[cad:warn", "[cad:error")

    def log(self, msg: str):
        """Append to the log panel (main thread; worker threads use sig_log.emit)."""
        msg = str(msg or "")
        if any(t in msg for t in self._ISSUE_TAGS):
            self._issues.append(msg)
        self.txtLog.appendPlainText(time.strftime("%H:%M:%S  ") + msg)
        self.txtLog.moveCursor(QTextCursor.MoveOperation.End)

    def _begin_task(self, title: str):
        self._issues = []
        self.log(f"===== {title} =====")

    def _issues_text(self, limit: int = 15) -> str:
        if not self._issues:
            return ""
        shown = self._issues[:limit]
        more = len(self._issues) - len(shown)
        txt = f"\n\n⚠ {len(self._issues)} warning(s)/error(s):\n" + "\n".join(shown)
        if more > 0:
            txt += f"\n… and {more} more (see Log)"
        return txt

    def _reset_for_new_input(self):
        """New input file: layer names / selection / map payload of the old file no longer apply."""
        self.lstLayers.clear()
        self._last_map_payload = {}

    # -------- DWG tools --------
    def refresh_dwg_status(self):
        st = dwg.detect_status()
        self.lblDwg.setText(str(st["summary"]))
        self.lblDwg.setToolTip("\n".join([
            f"ODA: {st['oda'] or '-'}",
            f"LibreDWG: {st['libredwg'] or '-'}",
            f"GDAL CAD driver (DWG R2000 only): {'yes' if st['gdal_cad'] else 'no'}",
        ]))
        self.btnGetLibre.setEnabled(dwg.libredwg_download_supported() and not self._busy)
        return st

    def on_set_oda(self):
        filt = "ODAFileConverter (ODAFileConverter*.exe)" if os.name == "nt" else "ODAFileConverter (ODAFileConverter*)"
        p, _ = QFileDialog.getOpenFileName(self, "Locate ODAFileConverter", "", filt)
        if p:
            dwg.set_oda_path(p)
            self.refresh_dwg_status()
        return bool(p)

    def on_set_libredwg(self):
        filt = "dwg2dxf (dwg2dxf*.exe)" if os.name == "nt" else "dwg2dxf (dwg2dxf*)"
        p, _ = QFileDialog.getOpenFileName(self, "Locate LibreDWG dwg2dxf", "", filt)
        if p:
            dwg.set_libredwg_path(p)
            self.refresh_dwg_status()
            self.log(f"dwg2dxf path set: {p}")
        return bool(p)

    def on_download_libredwg(self, then=None):
        if self._busy:
            return
        if not dwg.libredwg_download_supported():
            QMessageBox.information(self, "LibreDWG",
                                    "Automatic download is Windows-only. Please install LibreDWG "
                                    "(dwg2dxf) with your package manager, then press Re-detect.")
            return
        ok = QMessageBox.question(
            self, "Download LibreDWG",
            "Download LibreDWG (GPL-3.0, ~12 MB) from github.com/LibreDWG/libredwg/releases\n"
            f"into:\n{dwg.config_dir()}\n\nContinue?")
        if ok != QMessageBox.Yes:
            return
        self._set_busy(True)
        self.prog.setRange(0, 100)
        self.prog.setValue(0)

        def task_fn():
            return dwg.download_libredwg(on_percent=self.sig_percent.emit)

        def _done(_th, exe):
            self._set_busy(False)
            self.refresh_dwg_status()
            QMessageBox.information(self, "LibreDWG", f"LibreDWG ready:\n{exe}")
            if then:
                then()

        def _err(_th, msg):
            self._set_busy(False)
            QMessageBox.critical(self, "LibreDWG download failed",
                                 msg.split("--- TRACEBACK ---")[0] +
                                 "\n\nBehind a company proxy/firewall: download libredwg-<ver>-win64.zip "
                                 f"manually from {dwg.LIBREDWG_RELEASES_URL}, unzip it into\n"
                                 f"{os.path.join(dwg.config_dir(), 'libredwg')}\nand press Re-detect.")

        self._run_in_thread(task_fn, _done, _err)

    def _show_dwg_guidance(self, path: str, guidance: str):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Cannot read DWG")
        box.setText(guidance)
        b_lib = box.addButton("Download LibreDWG", QMessageBox.AcceptRole) if dwg.libredwg_download_supported() else None
        b_oda = box.addButton("Set ODA path…", QMessageBox.ActionRole)
        b_lw = box.addButton("Set dwg2dxf path…", QMessageBox.ActionRole)
        b_page = box.addButton("ODA download page", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if b_lib is not None and clicked is b_lib:
            self.on_download_libredwg(then=lambda: self._load_dwg(path))
        elif clicked is b_oda:
            if self.on_set_oda():
                self._load_dwg(path)
        elif clicked is b_lw:
            if self.on_set_libredwg():
                self._load_dwg(path)
        elif clicked is b_page:
            dwg.open_url(dwg.ODA_DOWNLOAD_URL)

    def _load_dwg(self, path: str):
        """ODA / LibreDWG -> temp DXF; else GDAL CAD (R2000); else guidance dialog."""
        self._set_busy(True)
        self._begin_task(f"Open DWG: {path}")

        def task_fn():
            try:
                return dwg.open_dwg(path, prefer="auto", dxf_version="ACAD2013",
                                    on_progress=self.sig_log.emit)
            except dwg.DwgUnavailableError as ex:
                return ("unavailable", ex.guidance)

        def _done(_th, res):
            self._set_busy(False)
            kind, value = res
            if kind == "unavailable":
                self.log("[error] no DWG reader could open this file")
                self._show_dwg_guidance(path, value)
                return
            self._reset_for_new_input()
            if kind == "dxf":
                self._temp_files.append(value)
                self._files = [value]
                self.inPath.setText(f"{path}  (via temp DXF)")
                self.log("DWG converted to a temporary DXF. You can Analyze / Show / Convert now.")
            else:
                self._files = [value]
                self.inPath.setText(f"{path}  (GDAL CAD driver)")
                QMessageBox.information(
                    self, "Info",
                    "No ODA / LibreDWG found — reading this DWG R2000 directly with GDAL.\n"
                    "Blocks are not kept/merged, and hatches, splines and some entities may be missing.\n"
                    "Install ODA or download LibreDWG for full results.")
                self.log("[warn] DWG read directly with GDAL CAD driver (R2000; limited entities)")

        def _err(_th, msg):
            self._set_busy(False)
            self.log("[error] " + msg)
            QMessageBox.critical(self, "Error", msg.split("--- TRACEBACK ---")[0])

        self._run_in_thread(task_fn, _done, _err)

    def _append_layers(self, layers: List[str]):
        self.lstLayers.clear()
        for name in layers:
            it = QListWidgetItem(name)
            it.setData(Qt.UserRole, name)
            self.lstLayers.addItem(it)

    def _selected_layers(self) -> Optional[List[str]]:
        items = self.lstLayers.selectedItems()
        if not items:
            return None  # None => all
        return [it.data(Qt.UserRole) for it in items]

    # -------- UI events --------
    def on_select_all_layers(self):
        self.lstLayers.selectAll()

    def on_clear_layers(self):
        self.lstLayers.clearSelection()

    def on_pick(self):
        if self._busy:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose CAD file", "",
            "CAD Files (*.dxf *.dwg);;DXF Files (*.dxf);;DWG Files (*.dwg)"
        )
        if not path:
            return

        ext = os.path.splitext(path)[1].lower()
        if ext == ".dwg":
            self._load_dwg(path)
            return

        # default DXF path
        self._reset_for_new_input()
        self.inPath.setText(path)
        self._files = [path]
        self.log(f"Input: {path}  — press 'Analyze Layers' to list its layers")

    def on_pick_out(self):
        if self._busy:
            return
        if self.cmbDriver.currentText() == "GPKG":
            d, _ = QFileDialog.getSaveFileName(self, "Output GeoPackage", "", "GeoPackage (*.gpkg)")
            if d and not d.lower().endswith(".gpkg"):
                d += ".gpkg"
        else:
            d = QFileDialog.getExistingDirectory(self, "Choose Output Folder (Shapefiles)")
        if not d:
            return
        self.outPath.setText(d)
        self.log(f"Output: {d}")

    # -------- Actions --------
    def do_analyze(self):
        if self._busy:
            return
        if not self._files:
            QMessageBox.warning(self, "Notice", "Please choose a DXF/DWG file first.")
            return

        dxf_path = self._files[0]
        if not os.path.isfile(dxf_path):
            QMessageBox.critical(self, "Error", f"Input file not found:\n{dxf_path}")
            return

        self._set_busy(True)
        self._begin_task("Analyze layers")
        t0 = time.perf_counter()

        def task_fn():
            return fast_scan_layers(self._files)

        def _done(_th, layers: List[str]):
            dt = time.perf_counter() - t0
            self._set_busy(False)
            if not layers:
                QMessageBox.information(self, "Done", "No layers found.")
                return
            self._append_layers(layers)
            self.log(f"Found {len(layers)} layers ({dt:.2f}s)")
            QMessageBox.information(self, "Done", f"Found {len(layers)} layers. (time {dt:.2f}s)")

        def _err(_th, msg: str):
            self._set_busy(False)
            self.log("[error] " + msg)
            QMessageBox.critical(self, "Error", msg.split("--- TRACEBACK ---")[0])

        self._run_in_thread(task_fn, _done, _err)

    def do_show_in_map(self):
        if self._busy:
            return
        if not self._files:
            QMessageBox.warning(self, "Notice", "Please choose a DXF/DWG file first.")
            return

        try:
            src = validate_epsg(self.srcEpsg.text(), "Source EPSG", allow_empty=False)
        except ValueError as ex:
            QMessageBox.warning(self, "Coordinate system", str(ex))
            return

        target_layers = self._selected_layers()  # None => all
        keep_blocks = self.chkKeepBlocks.isChecked()
        mode = "keep-merge" if keep_blocks else "explode"

        self._set_busy(True)
        self._begin_task("Show in map")

        def task_fn():
            buckets = precise_convert(
                self._files,
                source_epsg=src,
                target_epsg=4326,      # web map
                include_3d=False,
                bbox_wgs84=None,
                target_layers=target_layers,
                block_mode=mode,
                merge_tolerance=0.5,   # lighter for preview
                on_progress=self.sig_log.emit,
            )
            result: Dict[str, dict] = {}
            truncated: List[str] = []
            MAX_FEAT = 20000
            for (layer, geom), gdf in buckets.items():
                if gdf.empty:
                    continue
                if len(gdf) > MAX_FEAT:
                    truncated.append(f"{layer} ({geom}): {MAX_FEAT:,} of {len(gdf):,}")
                    gdf = gdf.iloc[:MAX_FEAT].copy()
                try:
                    if str(getattr(gdf, "crs", None)).upper() not in ("EPSG:4326",):
                        gdf = gdf.to_crs(4326)
                except Exception:
                    pass
                try:
                    gj_obj = json.loads(gdf.to_json(drop_id=True))
                except Exception:
                    continue
                key = f"{layer} ({geom})"
                result[key] = gj_obj
            # compute bbox in WGS84 for auto-zoom
            bbox = compute_geojson_dict_bbox(result)  # (south, west, north, east) or None
            return {"layers": result, "bbox": bbox, "truncated": truncated}

        def _done(_th, payload: Dict[str, Any]):
            self._set_busy(False)
            if not payload or not isinstance(payload, dict):
                QMessageBox.information(self, "Map", "No features to show.")
                return
            layers = payload.get("layers") or {}
            bbox = payload.get("bbox")
            if not layers:
                QMessageBox.information(self, "Map", "No features to show.")
                return
            self._last_map_payload = layers  # store for "Zoom to selection"
            self.map.show_geojson(layers)
            if bbox:
                self.map.fit_bounds(tuple(bbox))  # (south, west, north, east)
            self.log(f"Map: {len(layers)} layer(s) shown")
            trunc = payload.get("truncated") or []
            if trunc:
                msg = ("Preview only shows the first features of very large layers "
                       "(the conversion itself is complete):\n" + "\n".join(trunc))
                self.log("[warn] " + msg.replace("\n", " | "))
                QMessageBox.information(self, "Map preview", msg)

        def _err(_th, msg: str):
            self._set_busy(False)
            self.log("[error] " + msg)
            QMessageBox.critical(self, "Error", msg.split("--- TRACEBACK ---")[0])

        self._run_in_thread(task_fn, _done, _err)

    def do_zoom_selection(self):
        """Zoom only to selected layers (using already shown payload)."""
        if not self._last_map_payload:
            QMessageBox.information(self, "Zoom", "Map has no layers yet. Use 'Show in Map' first.")
            return
        selected = self._selected_layers()
        bbox = compute_geojson_bbox_for_selection(self._last_map_payload, selected)
        if bbox:
            self.map.fit_bounds(bbox)
        else:
            QMessageBox.information(self, "Zoom", "No geometry found for the current selection.")

    def do_convert(self):
        if self._busy:
            return
        if not self._files:
            QMessageBox.warning(self, "Notice", "Please choose a DXF/DWG file first.")
            return

        dxf_path = self._files[0]
        if not os.path.isfile(dxf_path):
            QMessageBox.critical(self, "Error", f"Input file not found:\n{dxf_path}")
            return

        outp = self.outPath.text().strip()
        if not outp:
            QMessageBox.warning(self, "Notice", "Please choose an output folder.")
            return
        drv = "GPKG" if (self.cmbDriver.currentText() == "GPKG" or outp.lower().endswith(".gpkg")) else "ESRI Shapefile"
        try:
            # a .gpkg path is a FILE: create its parent folder, not a folder named *.gpkg
            folder = os.path.dirname(os.path.abspath(outp)) if outp.lower().endswith(".gpkg") else outp
            pathlib.Path(folder).mkdir(parents=True, exist_ok=True)
        except Exception as ex:
            QMessageBox.critical(self, "Error", f"Cannot create output folder:\n{outp}\n{ex}")
            return

        try:
            src = validate_epsg(self.srcEpsg.text(), "Source EPSG", allow_empty=False)
            tgt = validate_epsg(self.tgtEpsg.text(), "Target EPSG", allow_empty=True)
        except ValueError as ex:
            QMessageBox.warning(self, "Coordinate system", str(ex))
            return

        target_layers = self._selected_layers()
        keep_blocks = self.chkKeepBlocks.isChecked()
        mode = "keep-merge" if keep_blocks else "explode"
        merge_tol = float(self.spinMergeTol.value())
        overwrite = self.chkOverwrite.isChecked()   # read widgets here, never in the worker thread
        single = self.chkSingle.isChecked()

        self._set_busy(True)
        self._begin_task(f"Convert → {outp}  (EPSG:{src} → {('EPSG:' + str(tgt)) if tgt else 'no reprojection'}, "
                         f"{mode}, {drv}{', single layer per geometry' if single else ''}, layers: {', '.join(target_layers) if target_layers else 'all'})")
        t0 = time.perf_counter()

        def task_fn():
            buckets = precise_convert(
                self._files,
                source_epsg=src,
                target_epsg=tgt,
                include_3d=False,
                bbox_wgs84=None,
                target_layers=target_layers,
                block_mode=mode,
                merge_tolerance=merge_tol,
                on_progress=self.sig_log.emit,
            )
            written = write_outputs(
                buckets,
                out_path=outp,
                driver=drv,
                overwrite=overwrite,
                on_progress=self.sig_log.emit,
                single_layer_per_geom=single,
            )
            return written

        def _done(_th, written):
            self._set_busy(False)
            dt = time.perf_counter() - t0
            issues = self._issues_text()
            if not written:
                hint = "" if issues else ("\n\nCheck the layer selection (selected layers may not exist in this file) "
                                          "and the Log panel.")
                QMessageBox.warning(self, "Done", "No files were written." + hint + issues)
                return
            lines = [f"- {w['layer']} ({w['count']}) → {w['path']}" for w in written]
            summary = "\n".join(lines[:30]) + (f"\n… and {len(lines) - 30} more" if len(lines) > 30 else "")
            self.log(f"Done: {len(written)} layer(s) written in {dt:.2f}s" +
                     (f", {len(self._issues)} warning(s)/error(s)" if self._issues else ""))
            box = QMessageBox.warning if self._issues else QMessageBox.information
            box(self, "Done", f"Wrote {len(written)} layer(s) in {dt:.2f}s.\n\n{summary}{issues}")

        def _err(_th, msg: str):
            self._set_busy(False)
            self.log("[error] " + msg)
            QMessageBox.critical(self, "Error", msg.split("--- TRACEBACK ---")[0])

        self._run_in_thread(task_fn, _done, _err)

    def closeEvent(self, event):
        # cleanup temp DXFs created from DWG
        for p in list(self._temp_files):
            # the whole private temp folder (converters may leave extra files)
            shutil.rmtree(os.path.dirname(p), ignore_errors=True)
        self._temp_files.clear()

        # ensure no threads leak
        for th in list(self._threads):
            try:
                if th.isRunning():
                    th.quit()
                    th.wait(2000)
            except Exception:
                pass
        self._threads.clear()

        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.show()
    app.exec()
