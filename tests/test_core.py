"""Automated backend, importer, model-builder, and project-store tests."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import ezdxf
from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import main
import model_builder
import room_detect
from importers import cad, gis, svg


class ConfigTests(unittest.TestCase):
    def test_floor_normalization_and_sorting(self):
        self.assertEqual(config.norm_floor_id("GF"), "G")
        self.assertEqual(config.norm_floor_id("Ground Floor"), "G")
        self.assertEqual(config.norm_floor_id("Level 3"), "L3")
        self.assertEqual(config.norm_floor_id("b2"), "B2")
        self.assertEqual(config.floor_label("G"), "Ground Floor")
        self.assertEqual(config.floor_label("B1"), "Basement 1")
        ordered = sorted(["L2", "G", "B1", "L1", "LG", "UG"], key=config.floor_sort_key)
        self.assertEqual(ordered, ["B1", "LG", "G", "UG", "L1", "L2"])


class TaggingAndDirectoryTests(unittest.TestCase):
    def test_wall_layers_excluded_unless_explicit(self):
        feats = [{
            "type": "Feature",
            "properties": {"layer": "WALL 1 150", "type": "LWPOLYLINE", "closed": True},
            "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]},
        }, {
            "type": "Feature",
            "properties": {"layer": "0", "type": "LWPOLYLINE", "closed": True},
            "geometry": {"type": "Polygon", "coordinates": [[[20, 0], [30, 0], [30, 10], [20, 10], [20, 0]]]},
        }]
        tagged, _ = main._auto_tag_features(feats, "L1")
        self.assertNotEqual(tagged[0]["properties"].get("_kind"), "store")

        tagged_exp, _ = main._auto_tag_features(feats, "L1", store_layer_names=["WALL 1 150"])
        self.assertEqual(tagged_exp[0]["properties"].get("_kind"), "store")

    def test_centroid_tie_breaking_in_text_matching(self):
        feats = [
            {
                "type": "Feature",
                "properties": {"_kind": "store", "_floor": "L1", "layer": "L1_STORES"},
                "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]},
            },
            {
                "type": "Feature",
                "properties": {"_floor": "L1", "layer": "L1_TEXT_STORES", "text": "Corner Shop"},
                "geometry": {"type": "Point", "coordinates": [0.5, 0.5]},
            },
            {
                "type": "Feature",
                "properties": {"_floor": "L1", "layer": "L1_TEXT_STORES", "text": "Center Shop"},
                "geometry": {"type": "Point", "coordinates": [5.0, 5.0]},
            },
            {
                "type": "Feature",
                "properties": {"_floor": "L1", "layer": "L1_TEXT_UNITS", "text": "FAR-01"},
                "geometry": {"type": "Point", "coordinates": [9.5, 9.5]},
            },
            {
                "type": "Feature",
                "properties": {"_floor": "L1", "layer": "L1_TEXT_UNITS", "text": "CTR-01"},
                "geometry": {"type": "Point", "coordinates": [5.1, 4.9]},
            },
        ]
        out = main._apply_text_to_stores(feats)
        self.assertEqual(out[0]["properties"].get("name"), "Center Shop")
        self.assertEqual(out[0]["properties"].get("unitCode"), "CTR-01")

    def test_facility_detection_ignores_faucet_blocks(self):
        feats = [
            {"type": "Feature", "properties": {"layer": "0", "type": "INSERT", "source_block": "Faucet - Bathroom front"},
             "geometry": {"type": "Point", "coordinates": [1, 1]}},
            {"type": "Feature", "properties": {"layer": "0", "type": "INSERT", "source_block": "WC_1"},
             "geometry": {"type": "Point", "coordinates": [2, 2]}},
        ]
        tagged, _ = main._auto_tag_features(feats, "L1")
        self.assertNotEqual(tagged[0]["properties"].get("_kind"), "facility")
        self.assertEqual(tagged[1]["properties"].get("_kind"), "facility")
        self.assertEqual(tagged[1]["properties"].get("_facilityType"), "restroom")

    def test_store_id_deduplication(self):
        conv = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"_kind": "store", "unitCode": "A-01", "name": "One", "layer": "STORES"},
                    "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]},
                },
                {
                    "type": "Feature",
                    "properties": {"_kind": "store", "unitCode": "A-01", "name": "Two", "layer": "STORES"},
                    "geometry": {"type": "Polygon", "coordinates": [[[20, 0], [30, 0], [30, 10], [20, 10], [20, 0]]]},
                },
            ],
        }
        directory = main._build_directory_from_converted(conv, "L1")
        ids = [f["properties"]["id"] for f in directory["features"] if f["properties"].get("kind") == "store"]
        self.assertEqual(ids, ["a-01", "a-01-2"])


class ProjectStoreAndApiTests(unittest.TestCase):
    def test_staged_floor_files_multifloor_retag_model_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_projects = Path(tmp)
            with patch.object(main, "PROJECTS_DIR", fake_projects):
                pid = "proj_test_01"
                pdir = fake_projects / pid
                pdir.mkdir(parents=True)
                floor_frame = {
                    "type": "Feature",
                    "properties": {"layer": "WALLS", "type": "LWPOLYLINE", "closed": True, "_floor": "L1"},
                    "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [100, 0], [100, 80], [0, 80], [0, 0]]]},
                }
                l1_feat = {
                    "type": "Feature",
                    "properties": {"layer": "SHOP_UNITS", "type": "LWPOLYLINE", "closed": True, "_floor": "L1"},
                    "geometry": {"type": "Polygon", "coordinates": [[[5, 5], [25, 5], [25, 25], [5, 25], [5, 5]]]},
                }
                l2_frame = {
                    "type": "Feature",
                    "properties": {"layer": "WALLS", "type": "LWPOLYLINE", "closed": True, "_floor": "L2"},
                    "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [100, 0], [100, 80], [0, 80], [0, 0]]]},
                }
                l2_feat = {
                    "type": "Feature",
                    "properties": {"layer": "CUSTOM_RETAIL", "type": "LWPOLYLINE", "closed": True, "_floor": "L2"},
                    "geometry": {"type": "Polygon", "coordinates": [[[30, 5], [50, 5], [50, 25], [30, 25], [30, 5]]]},
                }
                conv = {"type": "FeatureCollection", "features": [floor_frame, l1_feat]}
                main._write_json(pdir / "converted.geojson", conv)
                staged_meta = main._write_staged_floors(pdir, [{"floor": "L2", "features": [l2_frame, l2_feat]}])
                self.assertEqual(len(staged_meta), 1)
                self.assertNotIn("features", staged_meta[0])
                self.assertTrue((pdir / staged_meta[0]["file"]).exists())

                manifest = {
                    "id": pid,
                    "name": "Test Mall",
                    "floor": "L1",
                    "stagedFloors": staged_meta,
                    "lastView": "review",
                }
                main._save_manifest(pid, manifest)

                # Rebuild with explicit storeLayerNames must re-tag L2 floor on disk too
                rebuilt = main.build_project_directory(pid, {"storeLayerNames": ["SHOP_UNITS", "CUSTOM_RETAIL"]})
                self.assertEqual(rebuilt["storesDetected"], 2)
                self.assertNotIn("features", rebuilt["project"]["stagedFloors"][0])

                # FileResponse endpoints
                self.assertIsInstance(main.get_project_directory(pid), FileResponse)
                self.assertIsInstance(main.get_project_floor(pid, Path(staged_meta[0]["file"]).name), FileResponse)

                # /model falls back to directory.geojson when no DXF exists
                mod = main.get_project_model(pid)
                self.assertEqual(mod["yAxis"], "down")
                self.assertEqual([f["id"] for f in mod["floors"]], ["L1", "L2"])

                # Snapshot create + list
                snap = main.snapshot_project(pid, {"name": "v1"})
                snaps = main.list_snapshots(pid)["snapshots"]
                self.assertEqual(len(snaps), 1)
                self.assertEqual(snaps[0]["snapshotId"], snap["snapshotId"])

                # Delete
                main.delete_project(pid)
                self.assertFalse(pdir.exists())
                with self.assertRaises(HTTPException) as ctx:
                    main.get_project(pid)
                self.assertEqual(ctx.exception.status_code, 404)

    def test_gemini_header_and_jpg_mime(self):
        captured = {}
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.read.return_value = json.dumps({
            "candidates": [{"content": {"parts": [{"text": json.dumps({"layers": []})}]}}]
        }).encode("utf-8")

        def fake_gemini(req, timeout=30):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            return fake_resp

        with patch.dict(os.environ, {"GEMINI_API_KEY": "secret-g", "LLM_PROVIDER": "gemini"}, clear=False):
            with patch.object(urllib.request, "urlopen", side_effect=fake_gemini):
                res = main.classify_layers({"layers": [{"name": "A", "count": 1}]})
        self.assertEqual(res["provider"], "gemini")
        self.assertNotIn("secret-g", captured["url"])
        self.assertEqual(captured["headers"].get("x-goog-api-key"), "secret-g")

        captured.clear()
        fake_resp2 = MagicMock()
        fake_resp2.__enter__.return_value = fake_resp2
        fake_resp2.read.return_value = json.dumps({
            "content": [{"type": "text", "text": json.dumps({"suggestions": []})}]
        }).encode("utf-8")

        def fake_anthropic(req, timeout=60):
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return fake_resp2

        up = UploadFile(file=io.BytesIO(b"jpg"), filename="plan.jpg", headers={"content-type": "application/octet-stream"})
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "secret-a"}, clear=False):
            with patch.object(urllib.request, "urlopen", side_effect=fake_anthropic):
                asyncio.run(main.trace_suggest(file=up))
        self.assertEqual(captured["body"]["messages"][0]["content"][0]["source"]["media_type"], "image/jpeg")


class ImporterAndModelBuilderTests(unittest.TestCase):
    def test_gpkg_sqli_readonly_and_wkb_3d(self):
        with tempfile.TemporaryDirectory() as tmp:
            gpkg = Path(tmp) / "t.gpkg"
            conn = sqlite3.connect(str(gpkg))
            conn.execute("CREATE TABLE gpkg_geometry_columns (table_name TEXT, column_name TEXT)")
            conn.execute("CREATE TABLE gpkg_spatial_ref_sys (srs_id INT, organization TEXT, organization_coordsys_id INT)")
            conn.execute("INSERT INTO gpkg_spatial_ref_sys VALUES (4326, 'EPSG', 4326)")
            conn.execute("CREATE TABLE real_pts (id INT, geom BLOB)")
            ptz = b"GP\x00\x00" + struct.pack("<IBIddd", 4326, 1, 1001, 1.5, 2.5, 3.5)
            conn.execute("INSERT INTO real_pts VALUES (1, ?)", (ptz,))
            conn.execute("INSERT INTO gpkg_geometry_columns VALUES ('real_pts', 'geom')")
            conn.execute("INSERT INTO gpkg_geometry_columns VALUES ('x\"; DROP TABLE real_pts; --', 'geom')")
            conn.commit()
            conn.close()

            feats, skipped, is_wgs84 = gis._read_gpkg(gpkg, "fb")
            self.assertTrue(is_wgs84)
            self.assertEqual(len(feats), 1)
            self.assertEqual(feats[0]["geometry"]["coordinates"], [1.5, 2.5])
            self.assertEqual(len(skipped), 1)

    def test_zip_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            zp = Path(tmp) / "bad.zip"
            with zipfile.ZipFile(str(zp), "w") as z:
                z.writestr("../escape.shp", b"x")
            with self.assertRaises(cad.ConversionError):
                gis._read_shapefile_zip(zp, "fb")

    def test_cad_nested_facility_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = ezdxf.new("R2018")
            doc.blocks.new("STAIR_A").add_line((0, 0), (1, 1))
            doc.blocks.new("WRAP").add_blockref("STAIR_A", (4, 5), dxfattribs={"layer": "L1_FACILITIES"})
            doc.modelspace().add_blockref("WRAP", (1, 2), dxfattribs={"layer": "0"})
            p = Path(tmp) / "nested.dxf"
            doc.saveas(str(p))
            res = cad.convert(p, coordinate_mode="indoor")
            facs = [f for f in res["features"] if f["properties"].get("is_facility_insert")]
            self.assertEqual(len(facs), 1)
            self.assertEqual(facs[0]["geometry"]["coordinates"], [5.0, 7.0])

    def test_svg_color_sanitization_and_m_command(self):
        bad = ET.fromstring('<rect stroke="red; background-image:url(x)" />')
        self.assertEqual(svg._color(bad, "#111111"), "#111111")
        good = ET.fromstring('<rect style="fill:#22aa44" />')
        self.assertEqual(svg._color(good, "#111111"), "#22aa44")
        geoms = svg._path_to_geoms("m 10 20 l 5 0 0 5 z", lambda x, y: (x, y))
        self.assertEqual(len(geoms), 1)
        self.assertEqual(geoms[0]["type"], "Polygon")

    def test_model_builder_largest_wall_outline_and_exact_coords(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = ezdxf.new("R2018")
            doc.layers.add("L1_WALLS")
            doc.layers.add("L1_FACILITIES")
            msp = doc.modelspace()
            msp.add_lwpolyline([(0, 0), (100, 0), (100, 80), (0, 80)], close=True, dxfattribs={"layer": "L1_WALLS"})
            msp.add_lwpolyline([(10, 10), (12, 10), (12, 12), (10, 12)], close=True, dxfattribs={"layer": "L1_WALLS"})
            doc.blocks.new("LIFT_A").add_line((0, 0), (1, 1))
            msp.add_blockref("LIFT_A", (14.5, 65.5), dxfattribs={"layer": "L1_FACILITIES"})
            p = Path(tmp) / "m.dxf"
            doc.saveas(str(p))
            mod = model_builder.build_model_from_dxf(p)
            fl = mod["floors"][0]
            self.assertEqual(fl["outline"], [[0.0, 0.0], [100.0, 0.0], [100.0, 80.0], [0.0, 80.0]])
            self.assertEqual((fl["connectors"][0]["x"], fl["connectors"][0]["y"]), (14.5, 65.5))


class SchemaV2Tests(unittest.TestCase):
    def _v1_model(self):
        return {"floors": [{
            "id": "L1", "label": "Level 1",
            "outline": [[0, 0], [10, 0], [10, 10], [0, 10]],
            "stores": [{"id": "s1", "name": "Room A", "code": "R1", "polygon": [[1, 1], [2, 1], [2, 2], [1, 2]]}],
            "voids": [[[5, 5], [6, 5], [6, 6], [5, 6]]],
            "connectors": [{"id": "LIFT_A", "type": "lift", "x": 3, "y": 3}],
            "entrance": {"x": 0, "y": 0},
            "wc": [{"x": 4, "y": 4}],
        }]}

    def test_v1_model_upgrades_to_v2_with_aliases(self):
        v2 = model_builder.normalize_model_v2(self._v1_model())
        self.assertEqual(v2["schemaVersion"], 2)
        fl = v2["floors"][0]
        self.assertEqual(fl["spaces"][0]["id"], "s1")
        self.assertTrue(fl["spaces"][0]["accessibility"]["stepFree"])
        self.assertEqual(fl["stores"][0]["polygon"], [[1.0, 1.0], [2.0, 1.0], [2.0, 2.0], [1.0, 2.0]])
        self.assertEqual(fl["entrances"][0]["x"], 0)
        self.assertEqual(fl["facilities"][0]["type"], "restroom")
        self.assertTrue(fl["connectors"][0]["accessible"])
        self.assertEqual(fl["obstacles"][0]["kind"], "void")

    def test_v2_normalization_is_idempotent(self):
        once = model_builder.normalize_model_v2(self._v1_model())
        twice = model_builder.normalize_model_v2(once)
        self.assertEqual(once, twice)

    def test_model_from_v1_directory_is_v2(self):
        directory = {"type": "FeatureCollection", "properties": {"defaultFloor": "L1"}, "features": [
            {"type": "Feature", "properties": {"kind": "store", "id": "a", "name": "Alpha", "unitCode": "A1", "floor": "L1",
                                               "description": "Reception", "accessibility": {"stepFree": False, "notes": "steps"}},
             "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}},
            {"type": "Feature", "properties": {"kind": "facility", "type": "restroom", "floor": "L1"},
             "geometry": {"type": "Point", "coordinates": [2, 2]}},
        ]}
        m = model_builder.build_model_from_directory(directory)
        self.assertEqual(m["schemaVersion"], 2)
        fl = m["floors"][0]
        self.assertEqual(fl["spaces"][0]["name"], "Alpha")
        self.assertEqual(fl["spaces"][0]["description"], "Reception")
        self.assertFalse(fl["spaces"][0]["accessibility"]["stepFree"])
        self.assertEqual([s["id"] for s in fl["stores"]], ["a"])


class RoomDetectionTests(unittest.TestCase):
    def _wall_features(self):
        feats = []

        def line(a, b):
            feats.append({"type": "Feature", "properties": {"layer": "WALL 1 150"},
                          "geometry": {"type": "LineString", "coordinates": [a, b]}})

        line([0, 0], [10, 0]); line([10, 0], [10, 10]); line([10, 10], [0, 10]); line([0, 10], [0, 0])
        line([0, 5], [10, 5])
        return feats

    def test_rooms_from_wall_lines(self):
        rooms = room_detect.detect_rooms(self._wall_features(), floor="L1")
        self.assertEqual(len(rooms), 2)
        self.assertTrue(all(r["properties"]["needsReview"] for r in rooms))
        self.assertTrue(all(r["properties"]["autoDetected"] == "wall-loop" for r in rooms))
        self.assertTrue(all(r["geometry"]["type"] == "Polygon" for r in rooms))

    def test_room_candidates_are_idempotent(self):
        once = main._add_room_candidates(self._wall_features(), "L1")
        twice = main._add_room_candidates(once, "L1")
        self.assertEqual(len([f for f in twice if f["properties"].get("autoDetected") == "wall-loop"]), 2)

    def test_directory_walls_are_kept_in_model(self):
        directory = {"features": [
            {"type": "Feature", "properties": {"kind": "wall", "floor": "L1"},
             "geometry": {"type": "LineString", "coordinates": [[0, 0], [10, 0]]}},
        ]}
        m = model_builder.build_model_from_directory(directory)
        self.assertEqual(m["floors"][0]["walls"], [[[0.0, 0.0], [10.0, 0.0]]])


class ElementRecognitionTests(unittest.TestCase):
    def test_element_from_props(self):
        self.assertEqual(main._element_from_props({'layer': 'WINDOWS', 'type': 'INSERT'})[0], 'window')
        self.assertEqual(main._element_from_props({'layer': '0', 'type': 'INSERT', 'source_block': 'PUERTA1'}),
                         ('door', 'door:single'))
        self.assertEqual(main._element_from_props({'layer': '0', 'type': 'INSERT', 'source_block': 'SLIDING_DOOR'}),
                         ('door', 'door:sliding'))
        self.assertEqual(main._element_from_props({'layer': '0', 'type': 'INSERT', 'source_block': 'sillon 1'})[0], 'furniture')
        self.assertEqual(main._element_from_props({'layer': 'OUTLETS', 'type': 'INSERT'})[0], 'electrical')
        self.assertEqual(main._element_from_props({'layer': 'COLUMNS', 'type': 'LINE'})[0], 'column')

    def test_window_is_not_a_facility(self):
        feats = [{"type": "Feature",
                  "properties": {"layer": "WINDOWS", "type": "INSERT"},
                  "geometry": {"type": "Point", "coordinates": [1, 1]}}]
        tagged, _ = main._auto_tag_features(feats, "L1")
        self.assertEqual(tagged[0]["properties"].get("entityClass"), "window")
        self.assertNotEqual(tagged[0]["properties"].get("_kind"), "facility")


if __name__ == "__main__":
    unittest.main()
