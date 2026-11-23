import asyncio
import re
import unittest

import config
from utils.fingerprint import build_init_script, new_fingerprint_context, random_fingerprint


class FingerprintDataTests(unittest.TestCase):
    def test_random_fingerprint_chromium_invariants(self):
        for _ in range(30):
            fp = random_fingerprint(major_ver="151")
            self.assertRegex(fp["chrome_ver"], r"^151\.\d+\.\d+\.\d+$")
            self.assertIn(fp["dm"], {0.25, 0.5, 1, 2, 4, 8})
            self.assertLessEqual(fp["dl"], 10.0)
            self.assertEqual(fp["rtt"] % 50, 0)
            self.assertIn(fp["platform_version"], {"10.0.0", "14.0.0", "15.0.0", "19.0.0"})
            self.assertIn(fp["hw"], {4, 6, 8, 12, 16, 20, 24})
            self.assertEqual(len(fp["audio_group_id"]), 64)
            self.assertEqual(len(fp["video_group_id"]), 64)
            self.assertNotIn("ANGLE_instanced_arrays", fp["gl2_exts"])
            self.assertNotIn("OES_vertex_array_object", fp["gl2_exts"])
            self.assertIn("WEBGL_debug_renderer_info", fp["gl_exts"])
            self.assertIn("WEBGL_debug_renderer_info", fp["gl2_exts"])

            script = build_init_script(fp)
            self.assertIn(fp["gpu_renderer"], script)
            self.assertIn(fp["chrome_ver"], script)


class FingerprintBrowserIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_browser_context_fingerprint_consistency(self):
        from playwright.async_api import async_playwright

        exe = config.get_chromium_path()
        async with async_playwright() as pw:
            browser, ctx, fp, _stats = await new_fingerprint_context(
                pw,
                headless=True,
                proxy_config=None,
                exe_path=exe,
                slow_mo=0,
                enable_save_data=False,
            )
            try:
                page = await ctx.new_page()
                await page.route(
                    "https://fingerprint.test.local/**",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body="<html><body><canvas id='c' width='64' height='64'></canvas></body></html>",
                    ),
                )
                await page.goto("https://fingerprint.test.local/index.html")

                result = await page.evaluate(
                    """async () => {
                        const uaHigh = await navigator.userAgentData.getHighEntropyValues([
                            'platformVersion', 'fullVersionList', 'formFactors', 'uaFullVersion'
                        ]);
                        const devices = await navigator.mediaDevices.enumerateDevices();

                        const c = document.getElementById('c');
                        const ctx2d = c.getContext('2d');
                        ctx2d.fillStyle = '#123456';
                        ctx2d.fillRect(0, 0, 64, 64);
                        const dataUrl = c.toDataURL();
                        const tm = ctx2d.measureText('Hello World');

                        const gl1Canvas = document.createElement('canvas');
                        const gl1 = gl1Canvas.getContext('webgl');
                        const gl2Canvas = document.createElement('canvas');
                        const gl2 = gl2Canvas.getContext('webgl2');

                        const gl1Dbg = gl1 ? gl1.getExtension('WEBGL_debug_renderer_info') : null;
                        const gl1Vendor = gl1Dbg ? gl1.getParameter(gl1Dbg.UNMASKED_VENDOR_WEBGL) : null;
                        const gl1Renderer = gl1Dbg ? gl1.getParameter(gl1Dbg.UNMASKED_RENDERER_WEBGL) : null;
                        const gl1Prec = gl1 ? gl1.getShaderPrecisionFormat(gl1.VERTEX_SHADER, gl1.HIGH_FLOAT) : null;
                        const gl1Exts = gl1 ? gl1.getSupportedExtensions() : [];
                        const gl2Exts = gl2 ? gl2.getSupportedExtensions() : [];

                        let workerData = null;
                        try {
                            const blob = new Blob([
                                'postMessage({ webdriver: navigator.webdriver, hw: navigator.hardwareConcurrency, dm: navigator.deviceMemory });'
                            ]);
                            const w = new Worker(URL.createObjectURL(blob));
                            workerData = await new Promise((resolve) => {
                                w.onmessage = (e) => resolve(e.data);
                                setTimeout(() => resolve(null), 2000);
                            });
                            w.terminate();
                        } catch (e) {}

                        return {
                            webdriver: navigator.webdriver,
                            hw: navigator.hardwareConcurrency,
                            dm: navigator.deviceMemory,
                            dl: navigator.connection ? navigator.connection.downlink : null,
                            rtt: navigator.connection ? navigator.connection.rtt : null,
                            connProto: window.NetworkInformation ? (navigator.connection instanceof NetworkInformation) : true,
                            uaProto: window.NavigatorUAData ? (navigator.userAgentData instanceof NavigatorUAData) : true,
                            orientProto: window.ScreenOrientation ? (screen.orientation instanceof ScreenOrientation) : true,
                            isExtended: screen.isExtended,
                            uaHigh,
                            devices: devices.map(d => ({ kind: d.kind, label: d.label, deviceId: d.deviceId, groupId: d.groupId })),
                            dataUrlOk: typeof dataUrl === 'string' && dataUrl.startsWith('data:image/png;base64,'),
                            tmWidth: tm.width,
                            gl1Vendor,
                            gl1Renderer,
                            gl1Prec: gl1Prec ? { rangeMin: gl1Prec.rangeMin, rangeMax: gl1Prec.rangeMax, precision: gl1Prec.precision } : null,
                            gl1HasInstanced: gl1Exts.includes('ANGLE_instanced_arrays'),
                            gl2HasInstanced: gl2Exts.includes('ANGLE_instanced_arrays'),
                            workerData,
                            fnToString: Function.prototype.toString.call(navigator.permissions.query),
                        };
                    }"""
                )

                self.assertIs(result["webdriver"], False)
                self.assertEqual(result["hw"], fp["hw"])
                self.assertEqual(result["dm"], fp["dm"])
                self.assertLessEqual(result["dm"], 8)
                self.assertLessEqual(result["dl"], 10.0)
                self.assertEqual(result["rtt"] % 50, 0)
                self.assertTrue(result["connProto"])
                self.assertTrue(result["uaProto"])
                self.assertTrue(result["orientProto"])
                self.assertIs(result["isExtended"], False)

                self.assertEqual(result["uaHigh"]["platformVersion"], fp["platform_version"])
                self.assertEqual(result["uaHigh"]["formFactors"], ["Desktop"])
                self.assertEqual(result["uaHigh"]["uaFullVersion"], fp["chrome_ver"])
                chrome_entry = next(
                    (b for b in result["uaHigh"]["fullVersionList"] if b["brand"] == "Google Chrome"),
                    None,
                )
                self.assertIsNotNone(chrome_entry)
                self.assertEqual(chrome_entry["version"], fp["chrome_ver"])

                self.assertEqual(len(result["devices"]), 3)
                for dev in result["devices"]:
                    self.assertEqual(dev["label"], "")
                    self.assertEqual(dev["deviceId"], "")
                    self.assertRegex(dev["groupId"], r"^[0-9a-f]{64}$")

                self.assertTrue(result["dataUrlOk"])
                self.assertGreater(result["tmWidth"], 0)
                if result["gl1Renderer"]:
                    self.assertEqual(result["gl1Vendor"], fp["gpu_vendor"])
                    self.assertEqual(result["gl1Renderer"], fp["gpu_renderer"])
                    self.assertEqual(result["gl1Prec"], {"rangeMin": 127, "rangeMax": 127, "precision": 23})
                    self.assertTrue(result["gl1HasInstanced"])
                    self.assertFalse(result["gl2HasInstanced"])

                self.assertIsNotNone(result["workerData"])
                self.assertIs(result["workerData"]["webdriver"], False)
                self.assertEqual(result["workerData"]["hw"], fp["hw"])
                self.assertEqual(result["workerData"]["dm"], fp["dm"])
                self.assertIn("[native code]", result["fnToString"])
            finally:
                await ctx.close()
                await browser.close()


if __name__ == "__main__":
    unittest.main()
