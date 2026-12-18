"""Pruebas de Bre-B: base temporal y sin transacciones bancarias reales."""
import json
import os
import unittest
from unittest.mock import patch

import test_pagos as base

m = base.m


class BrebTests(unittest.TestCase):
    # Reutiliza la base temporal y el cliente autenticado de las pruebas existentes.
    def setUp(self):
        base.PagosTests.setUp(self)
        self.config = patch.dict(os.environ, {"BREB_ENABLED": "1", "BREB_LLAVE": "LLAVE_REAL_NO_MOSTRAR", "BREB_TITULAR": "TITULAR_PRIVADO"})
        self.config.start()
        self.admin = m.app.test_client()
        with self.admin.session_transaction() as ses:
            ses["admin"] = True
            ses["_csrf"] = "csrf-admin"

    def tearDown(self):
        self.config.stop()
        base.PagosTests.tearDown(self)

    def datos(self, monto="6000", referencia="REF-12345"):
        return {"_csrf": "test-csrf-token", "monto": monto, "referencia": referencia,
                "fecha_transferencia": m.fecha_colombia().isoformat()}

    def reportar(self, monto="6000", referencia="REF-12345"):
        r = self.c.post("/pagos/breb", data=self.datos(monto, referencia))
        self.assertEqual(r.status_code, 302)
        return m.PagoBreb.query.filter_by(usuario_id=self.uid, estado="PENDING").one()

    def aprobar(self, pid, **extras):
        return self.admin.post(f"/admin/breb/{pid}/aprobar", data={"_csrf":"csrf-admin", "verificado":"1", **extras})

    def registrar(self, uid=None, monto="6000", referencia="REF-12345", verificado="1"):
        return self.admin.post(f"/admin/usuario/{uid or self.uid}/breb",
                               data={**self.datos(monto, referencia), "_csrf":"csrf-admin", "verificado":verificado})

    def cuenta(self, uid=None):
        m.db.session.expire_all()
        return m.calcular_cuenta(uid or self.uid)

    def test_reporte_no_descuenta_solo_admin_confirma_abonos(self):
        p = self.reportar()
        pid = p.id
        self.assertIn(b"Confirmar pago", self.admin.get(f"/admin/usuario/{self.uid}").data)
        self.assertIn(b"transferencia por verificar", self.admin.get("/admin/panel").data)
        self.assertEqual(self.cuenta()["deuda_total"], 15000)
        r = self.c.post(f"/admin/breb/{pid}/aprobar", data={"_csrf":"test-csrf-token","verificado":"1"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.cuenta()["deuda_total"], 15000)
        self.assertEqual(self.aprobar(pid, verificado="0").status_code, 302)
        self.assertEqual(self.cuenta()["deuda_total"], 15000)
        self.assertEqual(self.admin.post(f"/admin/breb/{pid}/aprobar", data={"verificado":"1"}).status_code, 400)
        self.assertEqual(self.aprobar(pid).status_code, 302)
        self.assertEqual(self.cuenta()["deuda_total"], 9000)
        self.aprobar(pid)
        self.assertEqual(self.cuenta()["deuda_total"], 9000)
        self.registrar(monto="9000", referencia="REF-SEGUNDA")
        self.assertEqual(self.cuenta()["deuda_total"], 0)
        self.assertEqual(m.Consumo.query.count(), 1)
        self.assertEqual(m.PagoBreb.query.count(), 2)
        self.assertIn(b"Confirmado", self.c.get("/mis-consumos").data)

    def test_referencia_duplicada_entre_clientes_y_reporte_activo(self):
        p = self.reportar()
        self.c.post("/pagos/breb", data=self.datos("6000", "REF-OTRA"))
        self.assertEqual(m.PagoBreb.query.count(), 1)
        self.aprobar(p.id)
        self.registrar(self.otro_id, "6000", " ref- 12345 ")
        self.assertEqual(m.PagoBreb.query.count(), 1)
        self.assertEqual(self.cuenta(self.otro_id)["total_pagos"], 0)
        self.assertEqual(self.cuenta()["total_pagos"], 6000)

    def test_rechazar_y_corregir_no_borra_historial_y_permite_reasignar(self):
        p = self.reportar()
        self.admin.post(f"/admin/breb/{p.id}/rechazar", data={"_csrf":"csrf-admin", "motivo":"No se encontró el ingreso"})
        self.assertEqual(self.cuenta()["total_pagos"], 0)
        self.assertEqual(p.estado, "DECLINED")
        p2 = self.reportar()
        self.aprobar(p2.id)
        self.assertEqual(self.cuenta()["total_pagos"], 6000)
        self.admin.post(f"/admin/breb/{p2.id}/corregir", data={"_csrf":"csrf-admin", "motivo":"Cliente equivocado"})
        self.assertEqual(self.cuenta()["total_pagos"], 0)
        self.assertEqual(p2.estado, "VOIDED")
        self.assertIsNotNone(p2.fecha_confirmacion)
        self.registrar(self.otro_id)
        self.assertEqual(self.cuenta(self.otro_id)["credito"], 6000)
        self.assertEqual(m.PagoBreb.query.count(), 3)

    def test_valida_montos_fecha_y_csrf(self):
        self.assertEqual(self.c.post("/pagos/breb", data={"monto":"100"}).status_code, 400)
        for malo in ["0","-10","2.5","9999999999999999999999","NaN",""]:
            self.c.post("/pagos/breb", data=self.datos(malo))
        self.c.post("/pagos/breb", data={**self.datos(), "fecha_transferencia":"2099-01-01"})
        self.c.post("/pagos/breb", data=self.datos(referencia="<script>"))
        self.assertEqual(m.PagoBreb.query.count(), 0)
        self.registrar(verificado="0")
        self.assertEqual(m.PagoBreb.query.count(), 0)
        self.assertEqual(self.cuenta()["deuda_total"], 15000)

    def test_config_sandbox_sin_llaves_reales_y_bloquea_checkout(self):
        r = self.c.get("/pagos/breb")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"@SOLO_PRUEBA", r.data)
        self.assertNotIn(b"LLAVE_REAL_NO_MOSTRAR", r.data)
        self.assertIn(b"Pagar por llave", self.c.get("/panel").data)
        self.assertEqual(self.c.post("/pagos/iniciar", data={"_csrf":"test-csrf-token"}).status_code, 503)
        with patch.object(m, "ES_PRODUCCION", True), patch.dict(os.environ, {"BREB_LLAVE":""}):
            self.assertIsNone(m.breb_config())
            self.assertFalse(m.nuevos_pagos_habilitados())
        with patch.object(m, "ES_PRODUCCION", True), patch.dict(os.environ, {"BREB_LLAVE":"@LADYS_PRUEBA_REAL", "BREB_TITULAR":"LADYS"}):
            self.assertEqual(m.breb_config()["llave"], "@LADYS_PRUEBA_REAL")

    def test_wompi_anterior_permanece_y_credito_por_pago_tardio(self):
        with patch.dict(os.environ, {"BREB_ENABLED":"0"}):
            p = base.PagosTests.iniciar(self)
        tx = base.PagosTests.transaccion(self, p)
        evento = base.PagosTests.evento(self, tx)
        self.assertIn(b"Tienes un pago de Wompi", self.c.get("/pagos/breb").data)
        self.registrar(monto="6000")
        self.assertEqual(self.cuenta()["deuda_total"], 9000)
        with patch.object(m,"consultar_wompi",return_value=tx):
            self.assertEqual(self.c.post("/pagos/wompi/eventos", json=evento).status_code, 200)
        self.assertEqual(self.cuenta()["credito"], 6000)
        self.assertEqual(self.cuenta()["total_pagos"], 21000)
        self.assertEqual(m.Pago.query.count(), 1)

    def test_respaldo_pendiente_reintento_y_bloqueo_eliminacion(self):
        self.backupMock.return_value = False
        p = self.reportar()
        self.aprobar(p.id)
        self.assertEqual(self.cuenta()["deuda_total"], 9000)
        self.assertTrue(p.respaldo_pendiente)
        self.assertEqual(self.admin.get("/admin/panel").status_code, 200)
        self.assertEqual(self.admin.get(f"/admin/usuario/{self.uid}").status_code, 200)
        self.assertEqual(self.admin.post(f"/admin/consumo/eliminar/{self.cid}", data={"_csrf":"csrf-admin"}).status_code, 409)
        self.assertEqual(self.admin.post(f"/admin/usuario/eliminar/{self.uid}", data={"_csrf":"csrf-admin"}).status_code, 409)
        self.backupMock.return_value = True
        self.admin.post(f"/admin/breb/{p.id}/respaldo", data={"_csrf":"csrf-admin"})
        self.assertFalse(p.respaldo_pendiente)
        self.assertEqual(self.cuenta()["deuda_total"], 9000)

    def test_respaldo_json_contiene_breb_y_no_credenciales(self):
        self.registrar()
        self.backup.stop()
        try:
            with patch.dict(os.environ, {"BACKUP_URL":"https://script.google.com/macros/s/test/exec", "BACKUP_TOKEN":"test-token"}):
                with patch("urllib.request.urlopen") as http:
                    http.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
                    self.assertTrue(m.guardar_respaldo_drive("prueba"))
                    datos = json.loads(http.call_args.args[0].data)["respaldo"]
                    cliente = next(c for c in datos["clientes"] if c["id"] == self.uid)
                    self.assertEqual(cliente["total_pagos"], 6000)
                    self.assertEqual(cliente["saldo"], 9000)
                    self.assertEqual(cliente["pagos"][0]["tipo_registro"], "breb")
                    self.assertEqual(cliente["pagos"][0]["referencia"], "REF-12345")
                    self.assertNotIn("LLAVE_REAL_NO_MOSTRAR", str(datos))
                    self.assertNotIn("HASH_PRIVADO", str(datos))
        finally:
            self.backup.start()

    def test_creacion_aditiva_y_aislamiento(self):
        # Simula una base anterior con sus registros y sin la tabla nueva.
        m.db.session.remove()
        m.PagoBreb.__table__.drop(m.db.engine)
        m.db.create_all()
        self.assertEqual(self.cuenta()["deuda_total"], 15000)
        self.assertEqual(m.Consumo.query.count(), 1)
        p = self.reportar()
        p.ambiente = "prod"
        m.db.session.commit()
        with self.assertRaises(RuntimeError):
            m.validar_entorno_bd()
