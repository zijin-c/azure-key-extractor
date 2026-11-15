import asyncio
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import openpyxl
from playwright.sync_api import sync_playwright

from gui import task_backups as backups
from gui import auth
from modules.pipeline import Account, KeyResult
from test_admin_stats import DatabaseTestCase
from test_task_recovery import gui, batch
from utils.task_scope import task_scope


class TaskBackupTests(DatabaseTestCase):
    def new_task(self, user=None, accounts=None, **options):
        user = user or self.alice
        with task_scope(user):
            return batch.BatchManager.init_task(f"user_{user}",user,accounts or [Account("one@example.invalid","password")],**options)

    def row(self,email="one@example.invalid",success=True):
        return {"email":email,"password":"PASSWORD","totp_secret":"TOTP","success":success,
                "keys":{gui.PRODUCT_COLUMNS[0]:"SYNTHETIC-KEY"} if success else {},
                "message":"ok" if success else "failed","ts":"2026-11-15 10:01:02"}

    def checkpoint(self,task,email="one@example.invalid",success=True):
        backups.save_task(task,self.row(email,success))
        return backups.list_backups(task["user_id"])[0]["id"]

    def test_four_runs_keep_exactly_three_independent_of_other_users(self):
        bob=self.new_task(self.bob);bob_id=self.checkpoint(bob)
        ids=[self.checkpoint(self.new_task(),f"run-{n}@example.invalid") for n in range(4)]
        self.assertEqual([r["id"] for r in backups.list_backups(self.alice)],list(reversed(ids[1:])))
        self.assertEqual(len(list((backups._root()/f"user_{self.alice}").glob("*.json"))),3)
        self.assertIsNone(backups.read_backup(self.alice,ids[0]))
        self.assertIsNotNone(backups.read_backup(self.bob,bob_id))
        # Late callbacks from the expired run cannot resurrect a fourth file.
        old={**bob,"user_id":self.alice,"sid":f"user_{self.alice}","task_id":ids[0]}
        backups.save_task(old,self.row())
        self.assertEqual(len(backups.list_backups(self.alice)),3)
        self.assertIsNone(backups.read_backup(self.alice,ids[0]))

    def test_failed_fourth_checkpoint_does_not_remove_previous_three_files(self):
        ids=[self.checkpoint(self.new_task()) for _ in range(3)]
        with patch.object(backups,"_write",side_effect=OSError("synthetic disk error")):
            with self.assertRaises(OSError):self.checkpoint(self.new_task())
        self.assertEqual([r["id"] for r in backups.list_backups(self.alice)],list(reversed(ids)))
        self.assertTrue(all(backups._file(self.alice,identity).exists() for identity in ids))

    def test_empty_tasks_do_not_evict_nonempty_backups(self):
        existing=self.checkpoint(self.new_task())
        for _ in range(5):backups.save_task(self.new_task())
        self.assertEqual([r["id"] for r in backups.list_backups(self.alice)],[existing])

    def test_batches_recovery_and_repeated_callbacks_stay_in_one_backup(self):
        task=self.new_task(batch_size=1)
        identity=self.checkpoint(task)
        first=self.row()
        with task_scope(self.alice):
            batch.BatchManager.record_account_result(batch._dict_to_result(first))
            restored=batch.BatchManager.get_active_task()
        backups.save_task(json.loads(json.dumps(restored)))
        self.checkpoint(restored,"two@example.invalid",False)
        # A duplicate failure must preserve previously extracted keys.
        self.checkpoint(restored,success=False)
        document=backups.read_backup(self.alice,identity)
        self.assertEqual(len(document["results"]),2)
        self.assertEqual(document["results"][0]["keys"],first["keys"])
        self.assertTrue(document["results"][0]["success"])
        self.assertEqual(backups.list_backups(self.alice)[0]["total"],2)
        self.assertEqual(backups.list_backups(self.alice)[0]["succeeded"],1)
        self.assertEqual(len(backups.list_backups(self.alice)),1)

    def test_legacy_task_identity_is_stable_across_recovery(self):
        task=self.new_task();task["task_id"]=task["sid"]
        first=self.checkpoint(task)
        self.assertEqual(self.checkpoint(json.loads(json.dumps(task))),first)
        self.assertEqual(len(backups.list_backups(self.alice)),1)

    def test_personal_history_deletions_leave_full_backup_and_admin_deletion_leaves_history(self):
        task=self.new_task();backup_id=self.checkpoint(task)
        self.save()
        own=self.client(self.alice)
        item=auth.get_history(self.alice)[0]["id"]
        self.assertTrue(own.post("/api/history/delete",json={"ids":[item]}).get_json()["ok"])
        self.save()
        self.assertTrue(own.post("/api/history/clear",json={}).get_json()["ok"])
        self.assertEqual(auth.get_history(self.alice),[])
        self.assertEqual(backups.read_backup(self.alice,backup_id)["results"][0]["password"],"PASSWORD")
        self.save()
        stats=auth.get_admin_stats()
        result=self.client(self.admin).post(f"/api/admin/users/{self.alice}/backups/delete",json={"ids":[backup_id]})
        self.assertEqual(result.status_code,200)
        self.assertEqual(len(auth.get_history(self.alice)),1)
        self.assertEqual(auth.get_admin_stats(),stats)
        self.assertEqual(backups.list_backups(self.alice),[])
        self.assertFalse(backups._file(self.alice,backup_id).exists())

    def test_manual_delete_while_running_or_restarting_is_permanent(self):
        task=self.new_task();backup_id=self.checkpoint(task)
        backups.delete_backups(self.alice,[backup_id])
        self.checkpoint_if_any(task)
        task["completed_results"]=[self.row()]
        backups.save_task(task)
        backups.finish_task(task,"completed")
        self.assertEqual(backups.list_backups(self.alice),[])
        self.assertFalse(backups._file(self.alice,backup_id).exists())
        newer=self.checkpoint(self.new_task())
        self.assertNotEqual(newer,backup_id)

    def checkpoint_if_any(self,task):
        backups.save_task(task,self.row("later@example.invalid"))

    def test_selective_delete_is_scoped_and_validated_before_deleting_any_file(self):
        own=self.checkpoint(self.new_task());foreign=self.checkpoint(self.new_task(self.bob))
        client=self.client(self.admin);url=f"/api/admin/users/{self.alice}/backups/delete"
        self.assertEqual(client.post(url,json={"ids":[own,foreign]}).status_code,404)
        self.assertIsNotNone(backups.read_backup(self.alice,own))
        self.assertIsNotNone(backups.read_backup(self.bob,foreign))
        for payload in (None,{},[],{"ids":[]},{"ids":["../index.sqlite3"]},{"ids":[own]*4}):
            self.assertEqual(client.post(url,json=payload).status_code,400)
        second=self.checkpoint(self.new_task());third=self.checkpoint(self.new_task())
        self.assertEqual(client.post(url,json={"ids":[own,third]}).get_json()["deleted"],2)
        self.assertEqual([r["id"] for r in backups.list_backups(self.alice)],[second])

    def test_only_admin_can_list_download_or_delete_even_if_user_forges_role(self):
        backup_id=self.checkpoint(self.new_task())
        base=f"/api/admin/users/{self.alice}/backups"
        for user,code in ((None,401),(self.alice,403),(self.bob,403)):
            client=self.client(user)
            for path in (base,f"{base}/{backup_id}/download"):
                self.assertEqual(client.get(path).status_code,code)
            self.assertEqual(client.post(f"{base}/delete",json={"ids":[backup_id]}).status_code,code)
        client=self.client(self.admin)
        response=client.get(base)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.get_json()["limit"],3)
        self.assertEqual(response.headers["Cache-Control"],"no-store")
        self.assertNotIn("PASSWORD",response.get_data(as_text=True))
        self.assertNotIn("SYNTHETIC-KEY",response.get_data(as_text=True))
        self.assertEqual(client.get(f"/api/admin/users/{self.bob}/backups/{backup_id}/download").status_code,404)

    def test_excel_download_has_all_results_after_history_was_cleared(self):
        task=self.new_task();backup_id=self.checkpoint(task)
        self.checkpoint(task,"two@example.invalid",False)
        auth.clear_history(self.alice)
        response=self.client(self.admin).get(f"/api/admin/users/{self.alice}/backups/{backup_id}/download")
        self.assertEqual(response.status_code,200)
        workbook=openpyxl.load_workbook(io.BytesIO(response.data))
        self.addCleanup(workbook.close)
        sheet=workbook.worksheets[0]
        self.assertEqual(sheet.max_row,3)
        self.assertEqual(sheet.cell(2,3).value,"one@example.invalid")
        self.assertEqual(sheet.cell(2,4).value,"PASSWORD")
        self.assertEqual(sheet.cell(2,5).value,"TOTP")
        self.assertEqual(sheet.cell(2,8).value,"SYNTHETIC-KEY")
        self.assertEqual(sheet.cell(3,3).value,"two@example.invalid")
        self.assertEqual(workbook.worksheets[1].cell(3,2).value,1)
        self.assertIn("attachment;",response.headers["Content-Disposition"])
        self.assertEqual(response.headers["Cache-Control"],"no-store")
        self.assertEqual(list(Path(self.temp.name).glob("**/*.xlsx")),[])
        with patch("modules.excel_export._OPENPYXL_OK",False):
            response=self.client(self.admin).get(f"/api/admin/users/{self.alice}/backups/{backup_id}/download")
        self.assertIn(".csv",response.headers["Content-Disposition"])
        self.assertIn("SYNTHETIC-KEY",response.data.decode("utf-8-sig"))

    def test_concurrent_users_and_admin_reads_never_mix_results_or_exceed_retention(self):
        def extract(user):
            for n in range(5):
                task=self.new_task(user)
                self.checkpoint(task,f"user-{user}-run-{n}@example.invalid")
                for item in backups.list_backups(user):
                    rows=backups.read_backup(user,item["id"])["results"]
                    self.assertTrue(all(row["email"].startswith(f"user-{user}-") for row in rows))
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(extract,(self.alice,self.bob)))
        self.assertEqual([len(backups.list_backups(u)) for u in (self.alice,self.bob)],[3,3])

    def test_real_worker_backups_all_batches_and_partial_stop(self):
        for stop in (False,True):
            with self.subTest(stop=stop):
                accounts=[Account(f"worker-{n}@example.invalid","PASSWORD") for n in range(3)]
                task=self.new_task(accounts=accounts,batch_size=1)
                calls=[]
                async def pipeline(accounts,on_result,**kwargs):
                    calls.append(1)
                    result=KeyResult(accounts[0],True,keys={gui.PRODUCT_COLUMNS[0]:"WORKER-KEY"})
                    on_result(result)
                    if stop:
                        # Stop clears the queue before the worker's final backup/status flush.
                        batch.BatchManager.stop_task()
                        raise asyncio.CancelledError()
                    return [result]
                with task_scope(self.alice),patch.object(gui,"run_pipeline",pipeline), \
                     patch.object(gui.BrowserProcessManager,"cleanup_all",return_value=0), \
                     patch.object(gui,"release_system_memory"),patch.object(gui,"export_to_excel",return_value="synthetic.xlsx"):
                    gui._run_batch_worker(f"user_{self.alice}")
                rows=backups.list_backups(self.alice)
                self.assertEqual(rows[0]["id"],task["task_id"])
                self.assertEqual(rows[0]["total"],1 if stop else 3)
                self.assertEqual(rows[0]["status"],"stopped" if stop else "completed")
                self.assertEqual(len(calls),1 if stop else 3)

    def test_checkpoint_failure_is_repaired_by_next_full_checkpoint(self):
        task=self.new_task(accounts=[Account(f"repair-{n}@example.invalid","PASSWORD") for n in range(2)])
        original=backups._write;attempts=[]
        def fail_once(*args):
            attempts.append(1)
            if len(attempts)==1:raise OSError("synthetic disk error")
            return original(*args)
        async def pipeline(accounts,on_result,**kwargs):
            results=[KeyResult(account,True,keys={gui.PRODUCT_COLUMNS[0]:"KEY"}) for account in accounts]
            for result in results:on_result(result)
            return results
        with task_scope(self.alice),patch.object(gui,"run_pipeline",pipeline),patch.object(backups,"_write",fail_once), \
             patch.object(gui.BrowserProcessManager,"cleanup_all",return_value=0),patch.object(gui,"release_system_memory"), \
             patch.object(gui,"export_to_excel",return_value="synthetic.xlsx"),self.assertLogs(gui.app.logger,level="ERROR"):
            gui._run_batch_worker(f"user_{self.alice}")
        self.assertEqual(backups.list_backups(self.alice)[0]["total"],2)
        self.assertEqual(len(backups.read_backup(self.alice,task["task_id"])["results"]),2)

    def test_admin_can_download_select_and_delete_with_real_page_scripts(self):
        first=self.checkpoint(self.new_task());second=self.checkpoint(self.new_task())
        client=self.client(self.admin)
        html=client.get(f"/admin/users/{self.alice}").get_data(as_text=True)
        errors=[]
        with sync_playwright() as pw:
            root=Path(__file__).resolve().parents[1]
            candidates=list((root/"ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"))
            browser=pw.chromium.launch(headless=True,**({"executable_path":str(candidates[0])} if candidates else {}))
            try:
                page=browser.new_page(accept_downloads=True)
                page.on("pageerror",lambda error:errors.append(str(error)))
                def route(request_route):
                    request=request_route.request;url=urlsplit(request.url)
                    if url.path=="/":return request_route.fulfill(body=html,content_type="text/html")
                    response=client.open(url.path+('?' + url.query if url.query else ''),method=request.method,
                                         data=request.post_data,content_type=request.headers.get('content-type'))
                    try:
                        request_route.fulfill(status=response.status_code,body=response.data,headers=dict(response.headers))
                    finally:
                        response.close()
                page.route("**/*",route)
                page.goto("http://backups.test/")
                page.wait_for_function("document.querySelectorAll('#backups input[type=checkbox]').length===2")
                self.assertTrue(page.locator("#backups-delete").is_disabled())
                with page.expect_download() as download:
                    page.locator("#backups a").first.click()
                self.assertTrue(download.value.suggested_filename.endswith('.xlsx'))
                page.locator(f'#backups input[value="{first}"]').check()
                self.assertFalse(page.locator("#backups-delete").is_disabled())
                page.once("dialog",lambda dialog:dialog.dismiss())
                page.locator("#backups-delete").click()
                self.assertEqual(len(backups.list_backups(self.alice)),2)
                page.once("dialog",lambda dialog:dialog.accept())
                page.locator("#backups-delete").click()
                page.wait_for_function("document.querySelectorAll('#backups input[type=checkbox]').length===1")
                self.assertEqual([r["id"] for r in backups.list_backups(self.alice)],[second])
                page.locator("#backups-all").check()
                page.once("dialog",lambda dialog:dialog.accept())
                page.locator("#backups-delete").click()
                page.get_by_text("暂无备份。启用后有提取结果的任务会自动保存。",exact=True).wait_for()
                self.assertTrue(page.locator("#backups-delete").is_disabled())
                self.assertEqual(errors,[])
            finally:
                browser.close()
