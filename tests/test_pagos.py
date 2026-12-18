"""Pruebas locales: no envían pagos reales, consultan un Wompi simulado."""
import hashlib
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs
from pathlib import Path

TMP = tempfile.TemporaryDirectory()
os.environ.update({
    "SECRET_KEY": "test-secret-no-real",
    "ADMIN_USUARIO": "admin-prueba",
    "ADMIN_PASSWORD": "only-for-test",
    "DATABASE_URL": "sqlite:///" + (Path(TMP.name) / "test.db").as_posix(),
    "APP_ENV": "sandbox",
    "WOMPI_SANDBOX_ENABLED": "1",
    "WOMPI_PUBLIC_KEY": "pub_test_mock",
    "WOMPI_PRIVATE_KEY": "prv_test_mock",
    "WOMPI_EVENTS_SECRET": "test_events_mock",
    "WOMPI_INTEGRITY_SECRET": "test_integrity_mock",
})
# Los tests no deben utilizar configuración del Drive real.
os.environ.pop("BACKUP_URL", None)
os.environ.pop("BACKUP_TOKEN", None)
os.environ.pop("WOMPI_RETURN_URL", None)
os.environ.pop("WOMPI_NEW_PAYMENTS_ENABLED", None)
os.environ.pop("WOMPI_PRODUCTION_ENABLED", None)

import app as m


class PagosTests(unittest.TestCase):
    def setUp(self):
        self.ctx = m.app.app_context()
        self.ctx.push()
        m.db.session.remove()
        m.db.drop_all()
        m.db.create_all()
        self.u = m.Usuario(nombre="PRUEBA", telefono="3000000000", password="HASH_PRIVADO", codigo="CLAVE_PRIVADA")
        self.otro = m.Usuario(nombre="OTRO", telefono="3000000001", password="NO_EXPORTAR", codigo="CLAVE_PRIVADA2")
        self.producto = m.Producto(nombre="Empanada", precio=5000)
        m.db.session.add_all([self.u, self.otro, self.producto])
        m.db.session.flush()
        self.uid = self.u.id
        self.otro_id = self.otro.id
        self.pid = self.producto.id
        consumo = m.Consumo(usuario_id=self.uid, total=15000, fecha=m.datetime.now())
        m.db.session.add(consumo)
        m.db.session.flush()
        self.cid = consumo.id
        m.db.session.add(m.DetalleConsumo(consumo_id=consumo.id, producto_id=self.pid, cantidad=3, subtotal=15000))
        m.db.session.commit()
        self.c = m.app.test_client()
        with self.c.session_transaction() as ses:
            ses["usuario_id"] = self.uid
            ses["_csrf"] = "test-csrf-token"
        self.backup = patch.object(m, "guardar_respaldo_drive", return_value=True)
        self.backupMock = self.backup.start()

    def tearDown(self):
        self.backup.stop()
        m.db.session.remove()
        self.ctx.pop()

    def iniciar(self):
        response = self.c.post("/pagos/iniciar", data={"_csrf": "test-csrf-token", "monto": 1})
        self.assertEqual(response.status_code, 302)
        parsed = urlparse(response.location)
        self.assertEqual(parsed.hostname, "checkout.wompi.co")
        params = parse_qs(parsed.query)
        self.assertEqual(params["amount-in-cents"], ["1500000"])
        self.assertEqual(params["public-key"], ["pub_test_mock"])
        self.assertEqual(params["currency"], ["COP"])
        pago = m.Pago.query.filter_by(referencia=params["reference"][0]).one()
        self.assertEqual(params["signature:integrity"], [m.firma_pago(pago, "test_integrity_mock")])
        self.assertNotIn("prv_test_mock", response.location)
        return pago

    def transaccion(self, pago, estado="APPROVED", monto=1500000, moneda="COP", txid="test-001"):
        return {"id": txid, "reference": pago.referencia, "status": estado, "amount_in_cents": monto,
                "currency": moneda, "payment_method_type": "NEQUI"}

    def evento(self, tx, secreto="test_events_mock", entorno="test"):
        propiedades = ["transaction.id", "transaction.status", "transaction.amount_in_cents"]
        ts = 1766010000
        cadena = "".join(str(tx[prop.split(".")[-1]]) for prop in propiedades) + str(ts) + secreto
        return {"event": "transaction.updated", "data":{"transaction":tx.copy()}, "environment":entorno,
                "timestamp":ts, "signature":{"properties":propiedades,"checksum":hashlib.sha256(cadena.encode()).hexdigest()}}

    def webhook(self, tx, evento=None):
        with patch.object(m, "consultar_wompi", return_value=tx):
            return self.c.post("/pagos/wompi/eventos", json=evento if evento is not None else self.evento(tx))

    def deuda(self):
        m.db.session.expire_all()
        return m.calcular_cuenta(self.uid)["deuda_total"]

    def test_panel_checkout_csrf_y_reuso(self):
        page = self.c.get("/panel")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Pagar mi deuda", page.data)
        self.assertIn(b"$15.000", page.data)
        self.assertEqual(self.c.post("/pagos/iniciar", data={"_csrf": "invalido"}).status_code, 400)
        pago = self.iniciar()
        otro = self.iniciar()
        self.assertEqual(pago.id, otro.id)
        self.assertEqual(m.Pago.query.count(), 1)
        self.assertEqual(self.deuda(), 15000)

    def test_aprobado_y_evento_duplicado_mantiene_historial(self):
        pago = self.iniciar()
        tx = self.transaccion(pago)
        self.assertEqual(self.webhook(tx).status_code, 200)
        self.assertEqual(self.deuda(), 0)
        self.assertEqual(m.Consumo.query.count(), 1)
        self.assertEqual(self.webhook(tx).status_code, 200)
        self.assertEqual(self.deuda(), 0)
        self.assertEqual(m.Pago.query.count(), 1)
        self.assertEqual(self.backupMock.call_count, 1)
        panel = self.c.get("/panel")
        self.assertIn(b"$0", panel.data)
        self.assertNotIn(b"Pagar mi deuda", panel.data)
        historial = self.c.get("/mis-consumos")
        self.assertEqual(historial.status_code, 200)
        self.assertIn(b"Aprobado", historial.data)

    def test_pendiente_rechazado_y_nuevo_intento(self):
        pago = self.iniciar()
        self.assertEqual(self.webhook(self.transaccion(pago, "PENDING")).status_code, 200)
        self.assertEqual(self.deuda(), 15000)
        self.assertEqual(self.c.post("/pagos/iniciar", data={"_csrf": "test-csrf-token"}).status_code, 200)
        self.assertEqual(self.webhook(self.transaccion(pago, "DECLINED")).status_code, 200)
        self.assertEqual(self.deuda(), 15000)
        segundo = self.iniciar()
        self.assertNotEqual(segundo.id, pago.id)

    def test_seguridad_firmas_montos_y_ambiente(self):
        pago = self.iniciar()
        tx = self.transaccion(pago)
        self.assertEqual(self.webhook(tx, self.evento(tx, secreto="falso")).status_code, 401)
        self.assertEqual(self.webhook(tx, self.evento(tx, entorno="prod")).status_code, 400)
        self.assertEqual(self.webhook(self.transaccion(pago, monto=100)).status_code, 409)
        self.assertEqual(self.webhook(self.transaccion(pago, moneda="USD")).status_code, 409)
        self.assertEqual(self.deuda(), 15000)
        # La referencia del evento no está firmada por el ejemplo de Wompi;
        # la API independiente, y no el cuerpo del webhook, es la fuente de verdad.
        falso = self.evento(tx)
        falso["data"]["transaction"]["reference"] = "REFERENCIA-FALSA"
        self.assertEqual(self.webhook(tx, falso).status_code, 200)
        self.assertEqual(self.deuda(), 0)
        # Dos transacciones realmente aprobadas representan dos abonos.
        segunda = self.transaccion(pago, txid="otro-cobro-002")
        self.assertEqual(self.webhook(segunda).status_code, 200)
        self.assertEqual(self.webhook(segunda).status_code, 200)
        self.assertEqual(m.calcular_cuenta(self.uid)["credito"], 15000)
        self.assertEqual(m.PagoIntento.query.count(), 1)

    def test_misma_referencia_rechazada_y_aprobada(self):
        pago = self.iniciar()
        rechazo = self.transaccion(pago, "DECLINED")
        aprobado = self.transaccion(pago, txid="otro-002")
        self.assertEqual(self.webhook(rechazo).status_code, 200)
        self.assertEqual(self.deuda(), 15000)
        self.assertEqual(self.webhook(aprobado).status_code, 200)
        self.assertEqual(self.deuda(), 0)
        self.assertEqual(self.webhook(rechazo).status_code, 200)
        self.assertEqual(self.webhook(aprobado).status_code, 200)
        cuenta = m.calcular_cuenta(self.uid)
        self.assertEqual(cuenta["total_pagos"], 15000)
        self.assertEqual(cuenta["credito"], 0)
        self.assertEqual(m.PagoIntento.query.count(), 1)
        self.assertEqual(self.webhook(self.transaccion(pago, "VOIDED", txid="otro-002")).status_code, 200)
        self.assertEqual(self.deuda(), 15000)

    def test_intento_adicional_pendiente_impide_nueva_orden(self):
        pago = self.iniciar()
        self.webhook(self.transaccion(pago, "DECLINED"))
        t = self.transaccion(pago, "PENDING", txid="otro-002")
        self.assertEqual(self.webhook(t).status_code, 200)
        self.assertEqual(self.c.post("/pagos/iniciar", data={"_csrf":"test-csrf-token"}).status_code, 200)
        self.assertEqual(m.Pago.query.count(), 1)
        self.assertEqual(self.webhook(self.transaccion(pago, "APPROVED", txid="otro-002")).status_code, 200)
        self.assertEqual(self.deuda(), 0)

    def test_bloqueo_base_otro_ambiente(self):
        m.db.session.add(m.EntornoBD(id=1, ambiente="prod"))
        m.db.session.commit()
        with self.assertRaises(RuntimeError):
            m.validar_entorno_bd()

    def test_produccion_llaves_y_evento_separado(self):
        fake = {"WOMPI_PUBLIC_KEY":"pub_prod_mock", "WOMPI_PRIVATE_KEY":"prv_prod_mock",
                "WOMPI_EVENTS_SECRET":"prod_events_mock", "WOMPI_INTEGRITY_SECRET":"prod_integrity_mock",
                "WOMPI_PRODUCTION_ENABLED":"1", "WOMPI_SANDBOX_ENABLED":"0",
                "WOMPI_RETURN_URL":"https://test.invalid/pagos/retorno",
                "BACKUP_URL":"https://script.google.com/macros/s/test/exec", "BACKUP_TOKEN":"x"*40}
        with patch.object(m,"ES_PRODUCCION",True), patch.object(m,"WOMPI_AMBIENTE","prod"), patch.object(m,"WOMPI_API","https://production.wompi.co/v1"), patch.dict(os.environ,fake):
            self.assertIsNotNone(m.wompi_config())
            self.assertFalse(m.nuevos_pagos_habilitados())
            self.assertEqual(self.c.post("/pagos/iniciar",data={"_csrf":"test-csrf-token"}).status_code,503)
            self.assertEqual(self.c.post("/pagos/wompi/eventos",json={}).status_code,400)
            # Signed event only on production URL; direct provider call mocked.
            with patch.dict(os.environ,{"WOMPI_NEW_PAYMENTS_ENABLED":"1"}):
                r = self.c.post("/pagos/iniciar",data={"_csrf":"test-csrf-token"})
            self.assertEqual(r.status_code,302)
            self.assertIn("pub_prod_mock",r.location)
            orden = m.Pago.query.filter_by(ambiente="prod").one()
            self.assertTrue(orden.referencia.startswith("LADYS-PROD-"))
            tx = self.transaccion(orden)
            with patch.object(m,"consultar_wompi",return_value=tx):
                event = self.evento(tx,secreto="prod_events_mock",entorno="prod")
                self.assertEqual(self.c.post("/pagos/wompi/eventos-produccion",json=event).status_code,200)
                self.assertEqual(self.deuda(),0)
            with patch.dict(os.environ,{"WOMPI_PUBLIC_KEY":"pub_test_mock"}):
                self.assertIsNone(m.wompi_config())

    def test_retorno_verificado_aplica_solo_pago_del_cliente(self):
        pago = self.iniciar()
        tx = self.transaccion(pago)
        with patch.object(m, "consultar_wompi", return_value=tx):
            with self.c.session_transaction() as ses:
                ses["usuario_id"] = self.otro_id
            self.assertEqual(self.c.get("/pagos/retorno?id=test-001").status_code, 400)
            self.assertEqual(self.deuda(), 15000)
            with self.c.session_transaction() as ses:
                ses["usuario_id"] = self.uid
            self.assertEqual(self.c.get("/pagos/retorno?id=test-001").status_code, 200)
            self.assertEqual(self.deuda(), 0)
        # Evento posterior no duplica el pago.
        self.assertEqual(self.webhook(tx).status_code, 200)
        self.assertEqual(self.deuda(), 0)

    def test_orden_vencida_y_pago_tardio_conserva_credito(self):
        primero = self.iniciar()
        primero.expiracion = m.ahora_utc() - m.timedelta(seconds=1)
        m.db.session.commit()
        segundo = self.iniciar()
        self.assertNotEqual(primero.id, segundo.id)
        self.assertEqual(primero.estado, "EXPIRADO")
        self.webhook(self.transaccion(segundo, txid="test-002"))
        self.webhook(self.transaccion(primero, txid="test-001"))
        cuenta = m.calcular_cuenta(self.uid)
        self.assertEqual(cuenta["deuda_total"], 0)
        self.assertEqual(cuenta["credito"], 15000)
        self.assertEqual(cuenta["total_pagos"], 30000)
        self.assertEqual(m.Consumo.query.count(), 1)

    def test_anulacion_y_evento_antiguo(self):
        pago = self.iniciar()
        self.webhook(self.transaccion(pago))
        self.assertEqual(self.deuda(), 0)
        self.webhook(self.transaccion(pago, "PENDING"))
        self.assertEqual(self.deuda(), 0)
        self.webhook(self.transaccion(pago, "VOIDED"))
        self.assertEqual(self.deuda(), 15000)
        self.webhook(self.transaccion(pago, "APPROVED"))
        self.assertEqual(self.deuda(), 15000)

    def test_drive_falla_y_reintento(self):
        pago = self.iniciar()
        self.backupMock.return_value = False
        tx = self.transaccion(pago)
        self.assertEqual(self.webhook(tx).status_code, 503)
        self.assertEqual(self.deuda(), 0)
        self.assertTrue(m.db.session.get(m.Pago, pago.id).respaldo_pendiente)
        self.backupMock.return_value = True
        self.assertEqual(self.webhook(tx).status_code, 200)
        self.assertFalse(m.db.session.get(m.Pago, pago.id).respaldo_pendiente)
        self.assertEqual(self.deuda(), 0)

    def test_admin_y_sin_borrar_historial_confirmado(self):
        pago = self.iniciar()
        self.webhook(self.transaccion(pago))
        with self.c.session_transaction() as ses:
            ses["admin"] = True
        self.assertEqual(self.c.get("/admin/panel").status_code, 200)
        self.assertEqual(self.c.get(f"/admin/usuario/{self.uid}").status_code, 200)
        self.assertEqual(self.c.post(f"/admin/consumo/eliminar/{self.cid}", data={"_csrf":"test-csrf-token"}).status_code, 409)
        self.assertEqual(self.c.post(f"/admin/usuario/eliminar/{self.uid}", data={"_csrf":"test-csrf-token"}).status_code, 409)

    def test_bloqueo_produccion_y_api_autenticada(self):
        with patch.dict(os.environ, {"WOMPI_PUBLIC_KEY": "pub_prod_fake"}):
            self.assertIsNone(m.wompi_config())
            self.assertEqual(self.c.post("/pagos/iniciar", data={"_csrf":"test-csrf-token"}).status_code, 503)
        pago = self.iniciar()
        tx = self.transaccion(pago)
        with patch.object(m, "build_opener") as opener:
            respuesta = opener.return_value.open.return_value.__enter__.return_value
            respuesta.read.return_value = json.dumps({"data":tx}).encode()
            self.assertEqual(m.consultar_wompi(tx["id"], m.wompi_config()), tx)
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://sandbox.wompi.co/v1/transactions/test-001")
            self.assertEqual(req.get_header("Authorization"), "Bearer prv_test_mock")

    def test_creacion_cliente_y_consumo_originales(self):
        # Comprueba que la medida CSRF no rompe la operación original.
        c = m.app.test_client()
        self.assertEqual(c.get("/registro").status_code, 200)
        with c.session_transaction() as ses:
            csrf = ses["_csrf"]
        r = c.post("/registro", data={"_csrf":csrf, "nombre":"NUEVO", "telefono":"3000000002", "password":"prueba"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.location, "/registro-exitoso")
        self.assertEqual(c.get(r.location).status_code, 200)
        usuario = m.Usuario.query.filter_by(telefono="3000000002").one()
        self.assertEqual(len(usuario.codigo),16)
        self.assertNotIn(usuario.codigo,r.location)
        with c.session_transaction() as ses:
            ses["usuario_id"] = usuario.id
        self.assertEqual(c.get("/consumo").status_code, 200)
        with c.session_transaction() as ses:
            csrf = ses["_csrf"]
        self.assertEqual(c.post("/consumo", data={"_csrf":csrf, f"cantidad_{self.pid}":"2"}).status_code, 302)
        self.assertEqual(m.calcular_cuenta(usuario.id)["deuda_total"], 10000)

    def test_respaldo_saldo_y_sin_credenciales(self):
        pago = self.iniciar()
        self.webhook(self.transaccion(pago))
        self.backup.stop()
        try:
            with patch.dict(os.environ, {"BACKUP_URL":"https://script.google.com/macros/s/test/exec", "BACKUP_TOKEN":"test-token"}):
                with patch("urllib.request.urlopen") as http:
                    http.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
                    self.assertTrue(m.guardar_respaldo_drive("prueba"))
                    payload = json.loads(http.call_args.args[0].data)["respaldo"]
                    self.assertEqual(payload["ambiente_pagos"], "test")
                    cliente = next(c for c in payload["clientes"] if c["id"] == self.uid)
                    self.assertEqual(cliente["saldo"], 0)
                    self.assertEqual(cliente["total_pagos"], 15000)
                    self.assertEqual(cliente["pagos"][0]["estado"], "APPROVED")
                    self.assertNotIn("HASH_PRIVADO", str(payload))
                    self.assertNotIn("CLAVE_PRIVADA", str(payload))
        finally:
            self.backup.start()


def tearDownModule():
    with m.app.app_context():
        m.db.session.remove()
        m.db.engine.dispose()
    TMP.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
