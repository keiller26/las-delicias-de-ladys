"""Archivo de cuentas de prueba: no borra ni altera pagos existentes."""
import json
import os
import unittest
from unittest.mock import patch

import test_pagos as base

m = base.m


class ArchivoTests(unittest.TestCase):
    def setUp(self):
        base.PagosTests.setUp(self)
        self.env = patch.dict(os.environ, {"ARCHIVAR_CLIENTE_PRUEBA_ID": str(self.uid), "BREB_ENABLED": "0"})
        self.env.start()
        self.admin = m.app.test_client()
        with self.admin.session_transaction() as ses:
            ses["admin"] = True
            ses["_csrf"] = "archivo-csrf"

    def tearDown(self):
        self.env.stop()
        base.PagosTests.tearDown(self)

    def cambiar(self, accion="archivar", uid=None, **extras):
        return self.admin.post(f"/admin/usuario/{uid or self.uid}/archivo-prueba",
            data={"_csrf": "archivo-csrf", "confirmar": "1", "accion": accion, **extras})

    def test_acceso_limitado_admin_csrf_y_id(self):
        path = f"/admin/usuario/{self.uid}/archivo-prueba"
        self.assertEqual(self.c.post(path, data={"_csrf": "test-csrf-token", "confirmar": "1", "accion":"archivar"}).status_code, 302)
        self.assertFalse(m.cliente_archivado(self.uid))
        self.assertEqual(self.admin.post(path, data={"confirmar":"1", "accion":"archivar"}).status_code, 400)
        self.assertEqual(self.cambiar(uid=self.otro_id).status_code, 403)
        self.assertEqual(self.cambiar(confirmar="0").status_code, 400)
        with patch.dict(os.environ, {"ARCHIVAR_CLIENTE_PRUEBA_ID": ""}):
            self.assertEqual(self.cambiar().status_code, 403)
        self.assertEqual(m.ClientePruebaArchivado.query.count(), 0)

    def test_archivo_con_pago_aprobado_preserva_historial_y_separa_saldos(self):
        pago = base.PagosTests.iniciar(self)
        tx = base.PagosTests.transaccion(self, pago)
        with patch.object(m, "consultar_wompi", return_value=tx):
            self.assertEqual(self.c.post("/pagos/wompi/eventos", json=base.PagosTests.evento(self,tx)).status_code,200)
        self.assertEqual(self.cambiar().status_code,302)
        self.assertTrue(m.cliente_archivado(self.uid))
        self.assertFalse(m.cliente_archivado(self.otro_id))
        self.assertEqual(m.Usuario.query.count(),2)
        self.assertEqual(m.Consumo.query.count(),1)
        self.assertEqual(m.Pago.query.count(),1)
        self.assertEqual(m.calcular_cuenta(self.uid)["total_pagos"],15000)
        self.assertEqual(self.c.get("/panel").status_code,302)
        r = self.admin.get("/admin/panel")
        self.assertEqual(r.status_code,200)
        self.assertIn(b"Clientes de prueba archivados (1)",r.data)
        self.assertIn(b"Pagos registrados de pruebas archivadas: $15.000",r.data)
        self.assertIn(b"Ver historial archivado",r.data)
        self.assertIn(b"Cuenta de prueba archivada", self.admin.get(f"/admin/usuario/{self.uid}").data)
        self.assertEqual(self.admin.post(f"/admin/usuario/eliminar/{self.uid}", data={"_csrf":"archivo-csrf"}).status_code,409)
        with patch.dict(os.environ, {"ARCHIVAR_CLIENTE_PRUEBA_ID": ""}):
            self.assertTrue(m.cliente_archivado(self.uid))
            self.assertNotIn(b"Reactivar cuenta</button>", self.admin.get(f"/admin/usuario/{self.uid}").data)

    def test_archivo_excluye_deuda_y_reactivar_revierte_solo_marca(self):
        self.cambiar()
        def receptor(sender, template, context, **kwargs):
            capturados.append(context.copy())
        capturados = []
        from flask import template_rendered
        with template_rendered.connected_to(receptor, m.app):
            self.assertEqual(self.admin.get("/admin/panel").status_code,200)
        ctx = capturados[-1]
        self.assertEqual(ctx["total_clientes"],1)
        self.assertEqual(ctx["total_consumos"],0)
        self.assertEqual(ctx["total_pendiente"],0)
        self.assertEqual(ctx["cuentas_archivadas"][self.uid]["deuda_total"],15000)
        # No se libera el teléfono ni el código. La reactivación recupera el acceso.
        with self.c.session_transaction() as ses:
            ses["_csrf"]="test-csrf-token"
        self.assertEqual(self.c.post("/login",data={"_csrf":"test-csrf-token","codigo":self.u.codigo}).status_code,200)
        self.assertIn(b"cuenta inactiva",self.c.post("/login",data={"_csrf":"test-csrf-token","codigo":self.u.codigo}).data)
        self.assertEqual(self.cambiar("reactivar").status_code,302)
        self.assertFalse(m.cliente_archivado(self.uid))
        with self.c.session_transaction() as ses:
            ses["_csrf"]="test-csrf-token"
        self.assertEqual(self.c.post("/login",data={"_csrf":"test-csrf-token","codigo":self.u.codigo}).status_code,302)
        self.assertEqual(self.c.get("/panel").status_code,200)
        self.assertEqual(m.calcular_cuenta(self.uid)["deuda_total"],15000)

    def test_evento_tardio_wompi_sigue_conciliando(self):
        pago = base.PagosTests.iniciar(self)
        self.cambiar()
        tx = base.PagosTests.transaccion(self,pago)
        with patch.object(m,"consultar_wompi",return_value=tx):
            self.assertEqual(self.c.post("/pagos/wompi/eventos",json=base.PagosTests.evento(self,tx)).status_code,200)
        self.assertEqual(m.calcular_cuenta(self.uid)["total_pagos"],15000)
        self.assertTrue(m.cliente_archivado(self.uid))

    def test_respaldo_conserva_archivo_y_montos_originales(self):
        self.cambiar()
        self.backup.stop()
        try:
            with patch.dict(os.environ, {"BACKUP_URL":"https://script.google.com/macros/s/test/exec","BACKUP_TOKEN":"test"}):
                with patch("urllib.request.urlopen") as http:
                    http.return_value.__enter__.return_value.read.return_value=b'{"ok":true}'
                    self.assertTrue(m.guardar_respaldo_drive("prueba"))
                    data = json.loads(http.call_args.args[0].data)["respaldo"]
                    self.assertEqual(data["saldo_total"],15000)
                    self.assertEqual(data["activos"]["saldo_total"],0)
                    self.assertTrue(next(c for c in data["clientes"] if c["id"]==self.uid)["archivado_prueba"])
                    self.assertEqual(data["archivo_pruebas"][0]["usuario_id"],self.uid)
        finally:
            self.backup.start()
