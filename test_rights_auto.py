import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import shared
import rights_auto as auto
import wb_ops


class ComplaintAutomationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        p = patch.object(shared, "DATA", Path(temp.name))
        p.start()
        self.addCleanup(p.stop)
        shared.init()
        wb_ops.init_ops()
        auto.init()
        self.store = {"id":"wb-seller-a", "name":"Shop", "sandbox":False,"scopes":18,
                      "readonly":False,"connection_version":1,"expires":4000000000}
        with wb_ops._connection() as c:
            c.execute("""INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                       VALUES('wb-seller-a','Shop',X'',0,0,18,4000000000,1)""")
        self.key = "s" * 44
        env = patch.dict(os.environ, {"WB_CLAIMS_PROVIDER_KEYS":'{"wb-seller-a":"'+hashlib.sha256(self.key.encode()).hexdigest()+'"}'})
        env.start()
        self.addCleanup(env.stop)
        auto.configure(self.store, True)
        self.packet = {"store":"wb-seller-a", "sellerSid":"seller-a", "supplierId":"12",
                       "claim":{"id":"103","state":"pending","complete":True,"hasSellerReply":False,"supplierId":"12","nmIds":[41,42]}}

    def test_one_case_one_attempt_only_and_exact_receipt(self):
        def proof(store, case, nm, check):
            return {"nm":nm, "state":"absent", "at":auto.now()}
        with patch.object(auto,"dispose",side_effect=proof), patch.object(auto,"make_pdf",return_value=b"example"):
            for _ in range(4):
                r = auto.observe(self.store,self.packet)
                if r["action"]=="upload": break
            self.assertEqual(r["action"], "upload")
            self.assertEqual(auto.observe(self.store,self.packet)["action"], "verify")
            receipt=dict(self.packet, claimId="103",attemptId=r["attemptId"],pdfSha256=r["pdfSha256"],attachmentId="wb-attachment-1",event="uploaded")
            auto.receipt(self.store,receipt)
            self.assertEqual(auto.observe(self.store,self.packet)["action"], "send")
            self.assertEqual(auto.observe(self.store,self.packet)["action"], "verify")
            with self.assertRaises(ValueError):
                auto.receipt(self.store,dict(receipt,event="confirmed",replyText="different"))
            auto.receipt(self.store,dict(receipt,event="confirmed",replyText=r["text"]))
            self.assertEqual(auto.observe(self.store,self.packet)["phase"],"confirmed")

    def test_wrong_scope_unknown_status_closed_and_disabled(self):
        self.assertEqual(auto.provider_store(self.key),self.store["id"])
        self.assertIsNone(auto.provider_store("ordinary_browser_token"))
        with patch.object(auto,"dispose") as act:
            with self.assertRaises(PermissionError):
                auto.observe(self.store,dict(self.packet,sellerSid="other"))
            for change in ({"supplierId":"13"}, {"complete":False}, {"state":"closed"}, {"state":"withdrawn"}, {"hasSellerReply":True}):
                auto.observe(self.store,dict(self.packet,claim=dict(self.packet["claim"],**change)))
            auto.configure(self.store,False)
            with self.assertRaises(PermissionError):
                auto.observe(self.store,self.packet)
            act.assert_not_called()

    def test_missing_second_warehouse_stops_before_first_stock_write(self):
        card = {"sizes":[{"chrtID":900}]}
        with patch.object(wb_ops,"_by_id",return_value=card), patch.object(wb_ops,"_warehouses",return_value=[11,12]), \
             patch.object(wb_ops,"_stock",side_effect=[{900:7},{}]), patch.object(wb_ops,"wb") as write:
            with self.assertRaisesRegex(ValueError,"缺少规格"):
                auto.dispose(self.store,"103",41,lambda: None)
            write.assert_not_called()

    def test_historical_submission_skips_and_changed_evidence_cancels_grant(self):
        with wb_ops._connection() as db:
            db.execute("""INSERT INTO rights_cases(store_id,case_no,nm_id,reply_text,updated_at,submitted_at)
                          VALUES(?,?,?,?,?,?)""",(self.store["id"],"103",41,"test","yesterday","yesterday"))
        with patch.object(auto,"dispose") as act:
            self.assertEqual(auto.observe(self.store,self.packet)["phase"],"skipped")
            act.assert_not_called()
        claim = dict(self.packet["claim"],id="105", nmIds=[41])
        with patch.object(auto,"dispose",return_value={"nm":41,"at":auto.now(),"state":"absent"}), \
             patch.object(auto,"make_pdf",return_value=b"pdf"):
            result = auto.observe(self.store,dict(self.packet,claim=claim))
            changed = auto.observe(self.store,dict(self.packet,claim=dict(claim,nmIds=[41,42])))
            self.assertEqual(changed["phase"],"review")
            with self.assertRaises(ValueError):
                auto.receipt(self.store,dict(self.packet,claimId="105",attemptId=result["attemptId"],
                    pdfSha256=result["pdfSha256"],attachmentId="document",event="uploaded"))
            self.assertEqual(auto.observe(self.store,dict(self.packet,claim=claim))["action"],"verify")

    def test_manual_registration_without_a_provider_is_atomic_and_deduplicated(self):
        with patch.dict(os.environ,{"WB_CLAIMS_PROVIDER_KEYS":"{}"}), patch.object(wb_ops,"wb") as remote:
            first = auto.enqueue_manual(self.store,"AB-103",[42,"41",41])
            again = auto.enqueue_manual(self.store,"AB-103",[41,42])
            self.assertEqual(first,again)
            self.assertEqual([p["nm"] for p in first["products"]],[41,42])
            for claim,nms in (("AB-103",[41]), ("BAD\nNUMBER",[41]),("Any",[True]),("Any",[]),
                              ("Any",[1.0]),("Any",["１２"]),("Any",["-1"]),("Any",list(range(1,102)))):
                with self.assertRaises(ValueError):
                    auto.enqueue_manual(self.store,claim,nms)
            with self.assertRaises(ValueError):
                auto.get_manual(dict(self.store,owner_agent_id=19),"AB-103")
            with wb_ops._connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM rights_claims").fetchone()[0],1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM rights_items").fetchone()[0],2)
            remote.assert_not_called()

    def test_only_another_unverified_trash_request_blocks_absence_in_new_case(self):
        auto.enqueue_manual(self.store,"First",[41])
        auto.enqueue_manual(self.store,"Second",[41])
        with wb_ops._connection() as db:
            db.execute("UPDATE rights_items SET archived_intent=1 WHERE claim='First'")
        with patch.object(wb_ops,"_by_id",return_value=None):
            with self.assertRaisesRegex(ValueError,"暂未在回收站"):
                auto.dispose(self.store,"Second",41,lambda:None)
            with wb_ops._connection() as db:
                db.execute("UPDATE rights_items SET archive_verified=1 WHERE claim='First'")
            self.assertEqual(auto.dispose(self.store,"Second",41,lambda:None)["state"],"absent")
            with self.assertRaisesRegex(ValueError,"暂未在回收站"):
                auto.dispose(self.store,"First",41,lambda:None)

    def test_expired_lease_recovery_uncertain_archive_and_pdf_retry_keep_each_proof(self):
        auto.enqueue_manual(self.store,"A-105",[41,42])
        card = {"nmID":41,"sizes":[{"chrtID":900}]}
        where = ["active"]
        stock = {900:5}
        sent = []
        def by_id(store,nm,trash=False):
            if nm==41 and where[0] == ("trash" if trash else "active"):
                return card
        def write(store,area,path,method,body,**kw):
            sent.append((method,path))
            if method=="PUT":
                stock[900]=0
                return {}
            where[0]="between"
            raise shared.WBError("archive response lost")
        def ready():
            with wb_ops._connection() as db:
                db.execute("UPDATE rights_claims SET retry=0")
        with patch.object(shared,"store",return_value=self.store), patch.object(wb_ops,"_by_id",side_effect=by_id), \
             patch.object(wb_ops,"_warehouses",return_value=[9]), patch.object(wb_ops,"_stock",side_effect=lambda *a:dict(stock)), \
             patch.object(wb_ops,"wb",side_effect=write), patch.object(auto,"make_pdf",side_effect=[ValueError("PDF font unavailable"),b"%PDF-report"]) as pdf:
            auto.run_manual_one()
            self.assertEqual(len(sent),2)
            auto.init()
            ready()
            auto.run_manual_one()
            self.assertEqual(auto.get_manual(self.store,"A-105")["products"][0]["state"],"pending")
            where[0]="active"
            ready()
            auto.run_manual_one()
            self.assertEqual(len(sent),2)
            where[0]="trash"
            ready()
            auto.run_manual_one()
            older = auto.get_manual(self.store,"A-105")["products"][0]
            self.assertEqual((older["state"],older["sizes"],older["warehouses"]),("archived",[900],[9]))
            with wb_ops._connection() as db:
                db.execute("UPDATE rights_claims SET manual_until=?,manual_lease='lost-worker'",(auto.now()+10,))
            self.assertFalse(auto.run_manual_one())
            with patch.object(auto,"now",return_value=auto.now()+20):
                auto.run_manual_one()
                auto.run_manual_one()
            failed = auto.get_manual(self.store,"A-105")
            self.assertEqual(failed["products"][0],older)
            self.assertEqual(failed["products"][1]["state"],"absent")
            self.assertEqual(failed["phase"],"manual_processing")
            self.assertNotIn("pdfUrl",failed)
            auto.init()
            ready()
            auto.run_manual_one()
            self.assertEqual(pdf.call_count,2)
            self.assertFalse(auto.run_manual_one())
            done = auto.get_manual(self.store,"A-105")
            self.assertEqual(done["phase"],"manual_pdf")
            self.assertEqual(auto.proof(self.store,"A-105",done["attempt"]),b"%PDF-report")
            self.assertEqual(auto.enqueue_manual(self.store,"A-105",[41,42]),done)
            self.assertEqual(len(sent),2)

    def test_manual_and_provider_modes_never_dispatch_each_others_proofs(self):
        auto.enqueue_manual(self.store,"103",[41,42])
        with patch.object(shared,"store",return_value=self.store), patch.object(wb_ops,"_by_id",return_value=None), \
             patch.object(auto,"make_pdf",return_value=b"%PDF-manual"):
            for _ in range(3):
                auto.run_manual_one()
        attempt = auto.get_manual(self.store,"103")["attempt"]
        with self.assertRaises(PermissionError):
            auto.observe(self.store,self.packet)
        with self.assertRaises(ValueError):
            auto.proof(self.store,"103",attempt,provider=True)
        with self.assertRaises(ValueError):
            auto.receipt(self.store,dict(self.packet,claimId="103",attemptId=attempt,event="uncertain"))
        self.assertEqual(auto.get_manual(self.store,"103")["phase"],"manual_pdf")
        self.assertEqual(auto.proof(self.store,"103",attempt),b"%PDF-manual")
        other = dict(self.packet,claim=dict(self.packet["claim"],id="205",state="closed"))
        auto.observe(self.store,other)
        with self.assertRaises(ValueError):
            auto.enqueue_manual(self.store,"205",[41,42])

    def test_manual_resume_binds_current_revision_and_stops_when_old_case_submitted(self):
        auto.enqueue_manual(self.store,"A-200",[41])
        with wb_ops._connection() as db:
            db.execute("UPDATE stores SET connection_version=2 WHERE id=?",(self.store["id"],))
            db.execute("UPDATE rights_items SET archived_intent=1 WHERE claim='A-200'")
        current = dict(self.store,connection_version=2)
        with patch.object(shared,"store",return_value=current),patch.object(auto,"dispose") as dispose:
            auto.run_manual_one()
            self.assertEqual(auto.get_manual(current,"A-200")["phase"],"manual_review")
            dispose.assert_not_called()
            with self.assertRaises(ValueError):
                auto.enqueue_manual(self.store,"A-200",[41])
            self.assertEqual(auto.enqueue_manual(current,"A-200",[41])["phase"],"manual_processing")
            with wb_ops._connection() as db:
                self.assertEqual(db.execute("SELECT archived_intent FROM rights_items").fetchone()[0],1)
                db.execute("""INSERT INTO rights_cases(store_id,case_no,nm_id,reply_text,updated_at,submitted_at)
                    VALUES(?,'A-200',41,'','today','today')""",(self.store["id"],))
            auto.run_manual_one()
            self.assertEqual(auto.get_manual(current,"A-200")["phase"],"manual_review")
            with self.assertRaises(ValueError):
                auto.enqueue_manual(current,"A-200",[41])
            dispose.assert_not_called()
