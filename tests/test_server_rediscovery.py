"""Regression coverage for issue #4: server rediscovery preserves identity, services, and history."""
import csv
import importlib
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class ServerRediscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {'CMDB_DB': str(Path(directory.name) / 'test.db')})
        env.start()
        self.addCleanup(env.stop)
        self.app_module = importlib.import_module('app')
        self.app_module.DB_PATH = os.environ['CMDB_DB']
        self.app_module.init_db()
        self.client = self.app_module.app.test_client()

    def discover_with_host(self, hostname, ip_address, os_type='Linux',
                           os_version='Ubuntu 22.04', cpu_cores=4,
                           memory_gb=8, disk_gb=100):
        """Invoke POST /api/discover/local with deterministic host metrics."""
        fake_proc = SimpleNamespace(info={
            'pid': 101,
            'name': 'python3',
            'status': 'running',
            'memory_percent': 1.5,
        })
        fake_conn = SimpleNamespace(
            status='LISTEN',
            laddr=SimpleNamespace(port=5000, ip='127.0.0.1'),
            type=1,
        )
        with patch.object(self.app_module.socket, 'gethostname', return_value=hostname), \
             patch.object(self.app_module.socket, 'gethostbyname', return_value=ip_address), \
             patch.object(self.app_module.platform, 'system', return_value=os_type), \
             patch.object(self.app_module.platform, 'version', return_value=os_version), \
             patch.object(self.app_module.platform, 'platform', return_value=f'{os_type}-{os_version}'), \
             patch.object(self.app_module.platform, 'machine', return_value='x86_64'), \
             patch.object(self.app_module.platform, 'processor', return_value='x86_64'), \
             patch.object(self.app_module.psutil, 'cpu_count', return_value=cpu_cores), \
             patch.object(self.app_module.psutil, 'virtual_memory',
                          return_value=SimpleNamespace(total=memory_gb * (1024 ** 3))), \
             patch.object(self.app_module.psutil, 'disk_usage',
                          return_value=SimpleNamespace(total=disk_gb * (1024 ** 3))), \
             patch.object(self.app_module.psutil, 'process_iter', return_value=[fake_proc]), \
             patch.object(self.app_module.psutil, 'net_connections', return_value=[fake_conn]):
            return self.client.post('/api/discover/local')

    def query_one(self, sql, params=()):
        conn = self.app_module.get_db()
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def query_all(self, sql, params=()):
        conn = self.app_module.get_db()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def test_new_server_discovery(self):
        """Test B: Discovering a new server creates a valid server and history record."""
        response = self.discover_with_host(
            hostname='new-host-01',
            ip_address='10.0.0.10',
            os_type='Linux',
            os_version='Debian 12',
            cpu_cores=4,
            memory_gb=16,
            disk_gb=250,
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['data']['system']['hostname'], 'new-host-01')

        servers = self.query_all('SELECT * FROM servers WHERE hostname = ?', ('new-host-01',))
        self.assertEqual(len(servers), 1)
        server = servers[0]
        self.assertEqual(server['ip_address'], '10.0.0.10')
        self.assertEqual(server['os_type'], 'Linux')
        self.assertEqual(server['os_version'], 'Debian 12')
        self.assertEqual(server['cpu_cores'], 4)
        self.assertEqual(server['memory_gb'], 16.0)
        self.assertEqual(server['disk_gb'], 250.0)
        self.assertEqual(server['status'], 'active')
        self.assertIsNotNone(server['last_seen'])

        history = self.query_all('SELECT * FROM discovery_history WHERE server_id = ?', (server['id'],))
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['discovery_type'], 'local_discovery')

    def test_existing_server_rediscovery_preserves_id_services_and_history(self):
        """Test A: Rediscovering an existing server updates metadata without deleting services or history."""
        add_resp = self.client.post('/api/server/add', json={
            'hostname': 'web-01',
            'ip_address': '10.0.1.10',
            'os_type': 'Linux',
            'os_version': 'Ubuntu 20.04',
            'environment': 'staging',
            'owner': 'platform-team',
            'notes': 'hand-curated note',
        })
        self.assertEqual(add_resp.status_code, 200)
        server_id = add_resp.get_json()['server_id']

        update_resp = self.client.put(f'/api/server/{server_id}', json={
            'location': 'us-east-1',
        })
        self.assertEqual(update_resp.status_code, 200)

        svc_resp = self.client.post('/api/service/add', json={
            'server_id': server_id,
            'service_name': 'nginx',
            'port': 443,
            'protocol': 'https',
        })
        self.assertEqual(svc_resp.status_code, 200)
        service_id = svc_resp.get_json()['service_id']

        # Initial discovery creates the first discovery_history row.
        first_disc = self.discover_with_host(
            hostname='web-01',
            ip_address='10.0.1.10',
            os_type='Linux',
            os_version='Ubuntu 20.04',
            cpu_cores=2,
            memory_gb=4,
            disk_gb=50,
        )
        self.assertEqual(first_disc.status_code, 200)

        # Rediscover the same server with updated hardware/network facts.
        second_disc = self.discover_with_host(
            hostname='web-01',
            ip_address='10.0.1.99',
            os_type='Linux',
            os_version='Ubuntu 22.04 LTS',
            cpu_cores=8,
            memory_gb=32,
            disk_gb=500,
        )
        self.assertEqual(second_disc.status_code, 200)
        self.assertTrue(second_disc.get_json()['success'])

        server = self.query_one('SELECT * FROM servers WHERE hostname = ?', ('web-01',))
        self.assertIsNotNone(server)
        self.assertEqual(server['id'], server_id)
        # Discovered metadata updated
        self.assertEqual(server['ip_address'], '10.0.1.99')
        self.assertEqual(server['os_version'], 'Ubuntu 22.04 LTS')
        self.assertEqual(server['cpu_cores'], 8)
        self.assertEqual(server['memory_gb'], 32.0)
        self.assertEqual(server['disk_gb'], 500.0)
        self.assertEqual(server['status'], 'active')
        # Hand-curated metadata preserved
        self.assertEqual(server['environment'], 'staging')
        self.assertEqual(server['owner'], 'platform-team')
        self.assertEqual(server['location'], 'us-east-1')
        self.assertEqual(server['notes'], 'hand-curated note')

        # Services and both discovery_history entries remain intact and linked to server_id
        services = self.query_all('SELECT * FROM services WHERE server_id = ?', (server_id,))
        self.assertEqual(len(services), 1)
        self.assertEqual(services[0]['id'], service_id)
        self.assertEqual(services[0]['service_name'], 'nginx')

        history = self.query_all(
            'SELECT * FROM discovery_history WHERE server_id = ? ORDER BY id ASC',
            (server_id,),
        )
        self.assertEqual(len(history), 2)

    def test_repeated_rediscovery_no_duplicates_and_history_retained(self):
        """Test C: Repeated rediscovery creates no duplicate servers and retains all services and history."""
        first_resp = self.discover_with_host(
            hostname='repeat-host',
            ip_address='10.0.2.1',
            cpu_cores=2,
            memory_gb=4,
            disk_gb=40,
        )
        self.assertEqual(first_resp.status_code, 200)
        original_server = self.query_one('SELECT * FROM servers WHERE hostname = ?', ('repeat-host',))
        original_id = original_server['id']

        svc_resp = self.client.post('/api/service/add', json={
            'server_id': original_id,
            'service_name': 'api-gateway',
            'port': 8080,
        })
        self.assertEqual(svc_resp.status_code, 200)

        for idx in range(2, 5):
            resp = self.discover_with_host(
                hostname='repeat-host',
                ip_address=f'10.0.2.{idx}',
                cpu_cores=idx * 2,
                memory_gb=idx * 4,
                disk_gb=idx * 50,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.get_json()['success'])

        servers = self.query_all('SELECT * FROM servers WHERE hostname = ?', ('repeat-host',))
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]['id'], original_id)
        self.assertEqual(servers[0]['ip_address'], '10.0.2.4')
        self.assertEqual(servers[0]['cpu_cores'], 8)

        services = self.query_all('SELECT * FROM services WHERE server_id = ?', (original_id,))
        self.assertEqual(len(services), 1)
        self.assertEqual(services[0]['service_name'], 'api-gateway')

        history = self.query_all('SELECT * FROM discovery_history WHERE server_id = ?', (original_id,))
        self.assertEqual(len(history), 4)

        fk_violations = self.query_all('PRAGMA foreign_key_check')
        self.assertEqual(fk_violations, [])

    def test_relationship_integrity_across_services_dependencies_and_api(self):
        """Test D: Services, applications, dependencies, and API views remain linked after rediscovery."""
        app_resp = self.client.post('/api/application/add', json={
            'name': 'orders-api',
            'version': '2.0',
            'owner': 'checkout',
        })
        self.assertEqual(app_resp.status_code, 200)
        app_id = app_resp.get_json()['application_id']

        srv1_resp = self.client.post('/api/server/add', json={
            'hostname': 'app-node-01',
            'ip_address': '10.0.3.10',
            'environment': 'production',
        })
        srv2_resp = self.client.post('/api/server/add', json={
            'hostname': 'db-node-01',
            'ip_address': '10.0.3.20',
            'environment': 'production',
        })
        srv1_id = srv1_resp.get_json()['server_id']
        srv2_id = srv2_resp.get_json()['server_id']

        svc_app_resp = self.client.post('/api/service/add', json={
            'server_id': srv1_id,
            'application_id': app_id,
            'service_name': 'orders-http',
            'port': 8080,
        })
        svc_db_resp = self.client.post('/api/service/add', json={
            'server_id': srv2_id,
            'service_name': 'orders-db',
            'port': 5432,
        })
        svc_app_id = svc_app_resp.get_json()['service_id']
        svc_db_id = svc_db_resp.get_json()['service_id']

        dep_resp = self.client.post('/api/dependency/add', json={
            'source_service_id': svc_app_id,
            'target_service_id': svc_db_id,
            'dependency_type': 'requires',
            'description': 'Orders service reads orders database',
        })
        self.assertEqual(dep_resp.status_code, 200)

        # Rediscover both servers
        self.assertEqual(
            self.discover_with_host('app-node-01', '10.0.3.110', cpu_cores=8).status_code,
            200,
        )
        self.assertEqual(
            self.discover_with_host('db-node-01', '10.0.3.120', cpu_cores=16).status_code,
            200,
        )

        # Verify stats, exports, history, and detail pages
        stats = self.client.get('/api/stats').get_json()
        self.assertEqual(stats['servers']['total'], 2)
        self.assertEqual(stats['services']['total'], 2)
        self.assertEqual(stats['dependencies']['total'], 1)

        export_services = self.client.get('/api/export/services')
        exported_svcs = list(csv.DictReader(io.StringIO(export_services.get_data(as_text=True))))
        self.assertEqual(len(exported_svcs), 2)
        svc_by_name = {row['service_name']: row for row in exported_svcs}
        self.assertEqual(int(svc_by_name['orders-http']['server_id']), srv1_id)
        self.assertEqual(int(svc_by_name['orders-http']['application_id']), app_id)
        self.assertEqual(int(svc_by_name['orders-db']['server_id']), srv2_id)

        export_deps = self.client.get('/api/export/dependencies')
        exported_deps = list(csv.DictReader(io.StringIO(export_deps.get_data(as_text=True))))
        self.assertEqual(len(exported_deps), 1)
        self.assertEqual(int(exported_deps[0]['source_service_id']), svc_app_id)
        self.assertEqual(int(exported_deps[0]['target_service_id']), svc_db_id)

        history = self.client.get('/api/discovery/history').get_json()['history']
        self.assertEqual(len(history), 2)
        self.assertEqual({h['server_id'] for h in history}, {srv1_id, srv2_id})

        self.assertEqual(self.client.get(f'/server/{srv1_id}').status_code, 200)
        self.assertIn(b'orders-http', self.client.get(f'/server/{srv1_id}').data)
        self.assertEqual(self.client.get(f'/service/{svc_app_id}').status_code, 200)

        fk_violations = self.query_all('PRAGMA foreign_key_check')
        self.assertEqual(fk_violations, [])


if __name__ == '__main__':
    unittest.main()
