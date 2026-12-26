# CAD to GIS
A Python desktop application (PySide6) for converting CAD drawings — **DXF and DWG** — into GIS formats (Shapefile, GeoPackage), with a map preview.
It provides an easy-to-use graphical interface for scanning layers, selecting which layers to export, and handling CAD blocks either exploded or preserved (merged) before conversion.

---

## ✨ Features

- **Fast layer scanning**, including layers used only inside (nested) blocks  
- **Layer selection UI** with _Select All_ and _Clear All_ buttons  
- **Block handling modes**:
  - `explode` – break blocks into individual entities  
  - `keep-merge` – preserve blocks and merge into single geometries  
- **Precise coordinate transformation** with source & target EPSG codes  
- **Supports multi-layer output** – each layer saved as a separate Shapefile or GeoPackage layer  
- **Single layer per geometry type** (optional) – one `points` / `lines` / `polygons` table with the CAD layer in `cad_layer` and `feat_kind` (GEOMETRY / TEXT / BLOCK); idea and first implementation by Oisin-JK in the QGIS plugin (PR #6)  
- **Log panel** with progress, warnings and errors; a summary after each conversion lists what was written and what failed  
- **DWG support** without ODA (see below) and **damaged-DXF recovery** (ezdxf recover)  
- Can be **built as a standalone executable** with PyInstaller  

---

## 📦 Installation

You can run the app from source or build an executable yourself.

### 1. From Source

**Requirements** (Python 3.9+ recommended):

```bash
pip install -r requirements.txt
```

Run the app:
```bash
python app.py
```

### 2. Build an executable (Windows)

Build it yourself with PyInstaller: `pip install pyinstaller` then `python tools/build_exe.py` → `dist/CAD_to_GIS/CAD_to_GIS.exe`.


## 📐 DWG support (no ODA required)

DWG files are opened through an automatic fallback chain:

| Order | Reader | Install | Notes |
|---|---|---|---|
| 1 | **ODA File Converter** | user installs it ([download](https://www.opendesign.com/guestfiles/oda_file_converter)) | Best quality. ODA states non-members may use it for **non-commercial purposes only** — check the licence for company use. |
| 2 | **LibreDWG** (`dwg2dxf`) | one-click **Download LibreDWG** (Windows, ~12 MB, GPL-3.0) or your package manager | Stored in `%APPDATA%\CAD_to_GIS\libredwg`. Newer entity types may be less complete than ODA. |
| 3 | **GDAL CAD driver** | built into GDAL/QGIS | **DWG R2000 (AC1015) only**; blocks are not merged, hatches/splines may be missing. |
| — | none | — | A dialog explains the options (download LibreDWG / set ODA path / save as DXF). |

The UI shows which reader is active (**DWG reader** status) and offers *Set ODA path…*, *Download LibreDWG*, *ODA download page* and *Re-detect*.
Tool paths are remembered in `dwg_tools.json` in the first writable settings folder: Windows `%APPDATA%\CAD_to_GIS`, macOS `~/Library/Application Support/CAD_to_GIS`, Linux `~/.config/CAD_to_GIS` (fallbacks: `~/.cad_to_gis`, then a temp folder). Shared by the standalone app and the QGIS plugin.
Behind a proxy/firewall, download `libredwg-<ver>-win64.zip` manually from <https://github.com/LibreDWG/libredwg/releases>, unzip it into `%APPDATA%\CAD_to_GIS\libredwg\` and press *Re-detect*.

## 🚀 Usage

1. **Open a CAD file** – *Browse CAD…* and pick a DXF or DWG (DWG goes through the reader chain above).
2. **Analyze Layers** – lists every layer, including layers used inside blocks.
3. **Select layers** – pick some, or none for *all* (*Select All* / *Clear*). Choosing a new file clears the list.
4. **Coordinate systems** – Source EPSG (e.g. 3826 TWD97 / TM2) and optional Target EPSG (e.g. 4326). Invalid codes are rejected instead of silently replaced.
5. **Blocks** – *Keep blocks* (one feature per INSERT) or explode; set the line-merge tolerance.
6. **Output** – driver *ESRI Shapefile* (choose a folder) or *GPKG* (choose a `.gpkg` file). Optionally *Single layer per geometry type* for one points / lines / polygons table with a `cad_layer` attribute.
7. **Show in Map** (optional preview; very large layers show their first 20,000 features) and **Convert**.
   Progress, warnings and errors appear in the **Log** panel; the final summary lists any layer that failed.

![image](https://github.com/skyflying/CAD_to_GIS/blob/main/Image.jpg)


---

## 📝 Changelog

### 1.7.0 – 2026-12-26
- New option **Single layer per geometry type** (same as the QGIS plugin, contributed by Oisin-JK in plugin PR #6): one `points` / `lines` / `polygons` table instead of one per CAD layer; the CAD layer is kept in `cad_layer`, plus `feat_kind`. Also `--single-layer` in `tools/cli_convert.py`, which now writes GPKG when the output ends in `.gpkg`
- Conversion engine synced with plugin 1.6.1 (identical `conversion_service.py` / `dwg_support.py`)

### 1.6.1 – 2026-12-26
- Fixed start-up crash (`PermissionError`) when `~/.config` is not writable (seen on macOS): settings now go to the first writable folder (macOS `~/Library/Application Support/CAD_to_GIS`), and DWG tool detection never stops the app from starting

### 1.6.0 – 2026-12-26
- **Log panel**: engine progress, warnings and errors are shown; the conversion summary lists failed layers (write errors used to be invisible)
- Choosing a new input file clears the old layer list (stale selections could filter out everything → "No files were written")
- Source/Target EPSG are validated with pyproj; invalid input is rejected instead of silently falling back to 3826 / no reprojection
- Widget values are read before the worker thread starts (no Qt access from the background thread)
- Map preview tells you when a large layer was truncated to 20,000 features
- Damaged DXF files are opened with `ezdxf.recover` when `ezdxf.readfile` refuses them
- *Set dwg2dxf path…* button (LibreDWG installed somewhere else); DWG guidance text in English
- GPKG output: *Choose Output…* opens a save-file dialog when the driver is GPKG
- Removed the extra confirmation pop-ups after choosing input/output; README corrected; GPL-3.0 LICENSE added

### 1.5.0 – 2026-10-11
- DWG without ODA: ODA → LibreDWG (optional one-click download, Windows) → GDAL CAD driver (DWG R2000) → guidance dialog; DWG reader status row with *Set ODA path / Download LibreDWG / ODA download page / Re-detect*
- Fixed ODA File Converter call (wrong argument order; converted the whole input folder)
- Fixed crash in *Show in Map* (`QThread` destroyed while running: the custom `finished` signal shadowed `QThread.finished`)
- GPKG output no longer creates a *folder* named `xxx.gpkg`
- Line-merge tolerance from the UI was ignored – fixed
- Target EPSG and WGS84 bbox now applied in the ezdxf pipeline; OGR pipeline reprojects to EPSG:4326 too
- GPKG layers named `<Layer>_<GEOM>` (LINE/POLYGON/POINT of one CAD layer no longer overwrite each other)
- Chinese / non-ASCII layer names kept in output names (no more `__LINE.shp` collisions)
- Nested blocks, layer-0 inheritance, hatch polyline boundaries and holes, arcs across 0°, block attributes (`ATT_*`)
- OGR fallback: one feature per INSERT, block attributes by handle, UTF-8 for DXF R2007+
- Map preview works offline (bundled Leaflet inlined)
- Layer scan covers nested blocks
- `tools/cli_convert.py` accepts DWG; `app.py` runs from any folder and exits cleanly (explicit window teardown)
- Added `requirements.txt` and `tools/build_exe.py` (PyInstaller one-folder build)
- Startup check lists missing Python packages with the exact pip command; ezdxf is optional when GDAL (osgeo) is installed
