#!/usr/bin/env python3
"""
Simple CMDB - A lightweight Configuration Management Database
Using SQLite for storage and Flask for web interface
"""

from flask import Flask, render_template, request, jsonify, redirect, url_for, send_file
import sqlite3
import json
from datetime import datetime
import os
import psutil
import socket
import subprocess
import platform
from typing import Dict, List, Optional
import csv
import io

app = Flask(__name__)
app.config['SECRET_KEY'] = 'cmdb-secret-key-change-in-production'

# Database setup
DB_PATH = os.environ.get('CMDB_DB', 'cmdb.db')

def get_db():
    """Open a database connection.

    Enables SQLite foreign key enforcement on every connection (ISS-102):
    without PRAGMA foreign_keys = ON the ON DELETE CASCADE / SET NULL
    clauses declared in the schema are inert.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn

def init_db():
    """Initialize the CMDB database"""
    conn = get_db()
    c = conn.cursor()

    # Servers table
    c.execute('''
        CREATE TABLE IF NOT EXISTS servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hostname TEXT UNIQUE NOT NULL,
            ip_address TEXT,
            os_type TEXT,
            os_version TEXT,
            cpu_cores INTEGER,
            memory_gb REAL,
            disk_gb REAL,
            environment TEXT,
            status TEXT DEFAULT 'active',
            location TEXT,
            owner TEXT,
            notes TEXT,
            last_seen TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Applications table
    c.execute('''
        CREATE TABLE IF NOT EXISTS applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            version TEXT,
            type TEXT,
            language TEXT,
            repository_url TEXT,
            documentation_url TEXT,
            owner TEXT,
            criticality TEXT,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Services table
    c.execute('''
        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id INTEGER,
            application_id INTEGER,
            service_name TEXT NOT NULL,
            port INTEGER,
            protocol TEXT,
            status TEXT DEFAULT 'running',
            process_name TEXT,
            start_command TEXT,
            config_file TEXT,
            log_file TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (server_id) REFERENCES servers (id) ON DELETE CASCADE,
            FOREIGN KEY (application_id) REFERENCES applications (id) ON DELETE SET NULL
        )
    ''')

    # Dependencies table
    c.execute('''
        CREATE TABLE IF NOT EXISTS dependencies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_service_id INTEGER,
            target_service_id INTEGER,
            dependency_type TEXT,
            port INTEGER,
            protocol TEXT,
            description TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (source_service_id) REFERENCES services (id) ON DELETE CASCADE,
            FOREIGN KEY (target_service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    ''')

    # Discovery history table
    c.execute('''
        CREATE TABLE IF NOT EXISTS discovery_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id INTEGER,
            discovery_type TEXT,
            data TEXT,
            discovered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (server_id) REFERENCES servers (id) ON DELETE CASCADE
        )
    ''')

    conn.commit()
    conn.close()

# Routes
@app.route('/')
def index():
    """Main dashboard"""
    conn = get_db()
    c = conn.cursor()

    # Get statistics
    stats = {
        'servers': c.execute('SELECT COUNT(*) FROM servers').fetchone()[0],
        'applications': c.execute('SELECT COUNT(*) FROM applications').fetchone()[0],
        'services': c.execute('SELECT COUNT(*) FROM services').fetchone()[0],
        'dependencies': c.execute('SELECT COUNT(*) FROM dependencies').fetchone()[0]
    }

    # Get recent servers
    recent_servers = c.execute('''
        SELECT * FROM servers
        ORDER BY created_at DESC
        LIMIT 5
    ''').fetchall()

    conn.close()

    return render_template('dashboard.html', stats=stats, recent_servers=recent_servers)

@app.route('/servers')
def servers():
    """List all servers"""
    conn = get_db()
    c = conn.cursor()

    servers = c.execute('SELECT * FROM servers ORDER BY hostname').fetchall()
    conn.close()

    return render_template('servers.html', servers=servers)

@app.route('/server/<int:server_id>')
def server_detail(server_id):
    """Server details page"""
    conn = get_db()
    c = conn.cursor()

    server = c.execute('SELECT * FROM servers WHERE id = ?', (server_id,)).fetchone()

    services = c.execute('''
        SELECT s.*, a.name as app_name
        FROM services s
        LEFT JOIN applications a ON s.application_id = a.id
        WHERE s.server_id = ?
    ''', (server_id,)).fetchall()

    conn.close()

    return render_template('server_detail.html', server=server, services=services)

@app.route('/applications')
def applications():
    """List all applications"""
    conn = get_db()
    c = conn.cursor()

    apps = c.execute('SELECT * FROM applications ORDER BY name').fetchall()
    conn.close()

    return render_template('applications.html', applications=apps)

@app.route('/application/<int:app_id>')
def application_detail(app_id):
    """Application detail page"""
    conn = get_db()
    c = conn.cursor()

    # Get application details
    app = c.execute('SELECT * FROM applications WHERE id = ?', (app_id,)).fetchone()

    if not app:
        conn.close()
        return "Application not found", 404

    # Get services using this application
    services = c.execute('''
        SELECT s.*, srv.hostname
        FROM services s
        LEFT JOIN servers srv ON s.server_id = srv.id
        WHERE s.application_id = ?
    ''', (app_id,)).fetchall()

    conn.close()

    return render_template('application_detail.html', application=app, services=services)

@app.route('/services')
def services():
    """List all services with their relationships"""
    conn = get_db()
    c = conn.cursor()

    services_list = c.execute('''
        SELECT s.*, srv.hostname, a.name as app_name
        FROM services s
        LEFT JOIN servers srv ON s.server_id = srv.id
        LEFT JOIN applications a ON s.application_id = a.id
        ORDER BY s.service_name
    ''').fetchall()

    conn.close()

    return render_template('services.html', services=services_list)

@app.route('/service/<int:service_id>')
def service_detail(service_id):
    """Service detail page"""
    conn = get_db()
    c = conn.cursor()

    # Get service details with server and application info
    service = c.execute('''
        SELECT s.*, srv.hostname, srv.ip_address, a.name as app_name
        FROM services s
        LEFT JOIN servers srv ON s.server_id = srv.id
        LEFT JOIN applications a ON s.application_id = a.id
        WHERE s.id = ?
    ''', (service_id,)).fetchone()

    if not service:
        conn.close()
        return "Service not found", 404

    # Get dependencies where this service is involved
    dependencies_from = c.execute('''
        SELECT d.*, s2.service_name as target_name
        FROM dependencies d
        LEFT JOIN services s2 ON d.target_service_id = s2.id
        WHERE d.source_service_id = ?
    ''', (service_id,)).fetchall()

    dependencies_to = c.execute('''
        SELECT d.*, s1.service_name as source_name
        FROM dependencies d
        LEFT JOIN services s1 ON d.source_service_id = s1.id
        WHERE d.target_service_id = ?
    ''', (service_id,)).fetchall()

    conn.close()

    return render_template('service_detail.html',
                         service=service,
                         dependencies_from=dependencies_from,
                         dependencies_to=dependencies_to)

@app.route('/dependencies')
def dependencies():
    """Show service dependencies"""
    conn = get_db()
    c = conn.cursor()

    # Get all dependencies with service names
    deps = c.execute('''
        SELECT d.*,
               s1.service_name as source_name,
               s2.service_name as target_name
        FROM dependencies d
        LEFT JOIN services s1 ON d.source_service_id = s1.id
        LEFT JOIN services s2 ON d.target_service_id = s2.id
        ORDER BY s1.service_name, s2.service_name
    ''').fetchall()

    # Get services for dropdown
    services = c.execute('SELECT * FROM services ORDER BY service_name').fetchall()

    # Get critical services (those that many depend on)
    critical_services = c.execute('''
        SELECT s.service_name as name, COUNT(d.id) as dep_count
        FROM services s
        JOIN dependencies d ON s.id = d.target_service_id
        GROUP BY s.id
        ORDER BY dep_count DESC
        LIMIT 5
    ''').fetchall()

    # Get most dependent services (those that depend on many others)
    dependent_services = c.execute('''
        SELECT s.service_name as name, COUNT(d.id) as dep_count
        FROM services s
        JOIN dependencies d ON s.id = d.source_service_id
        GROUP BY s.id
        ORDER BY dep_count DESC
        LIMIT 5
    ''').fetchall()

    conn.close()

    return render_template('dependencies.html',
                         dependencies=deps,
                         services=services,
                         critical_services=critical_services,
                         dependent_services=dependent_services)

@app.route('/discover')
def discover():
    """Discovery page"""
    return render_template('discover.html')

@app.route('/api/discover/local', methods=['POST'])
def discover_local():
    """Discover local system information"""
    try:
        # Get system information
        hostname = socket.gethostname()
        ip_address = socket.gethostbyname(hostname)

        system_info = {
            'hostname': hostname,
            'ip_address': ip_address,
            'os_type': platform.system(),
            'os_version': platform.version(),
            'cpu_cores': psutil.cpu_count(),
            'memory_gb': round(psutil.virtual_memory().total / (1024**3), 2),
            'disk_gb': round(psutil.disk_usage('/').total / (1024**3), 2),
            'platform': platform.platform(),
            'architecture': platform.machine(),
            'processor': platform.processor()
        }

        # Get running services (processes)
        services = []
        for proc in psutil.process_iter(['pid', 'name', 'status', 'memory_percent']):
            try:
                pinfo = proc.info
                # psutil does not raise for a field it cannot read inside
                # process_iter(attrs=...): it sets the field to None. The
                # except clause below therefore never fires, and comparing
                # None to a float raised TypeError, which the outer handler
                # turned into a 500 for the whole endpoint (ISS-108). A
                # process whose memory cannot be read is simply not
                # significant.
                if (pinfo['memory_percent'] or 0) > 0.1:  # Only significant processes
                    services.append({
                        'name': pinfo['name'],
                        'pid': pinfo['pid'],
                        'status': pinfo['status'],
                        'memory_percent': round(pinfo['memory_percent'], 2)
                    })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # Get network connections
        connections = []
        for conn in psutil.net_connections(kind='inet'):
            if conn.status == 'LISTEN':
                connections.append({
                    'port': conn.laddr.port,
                    'address': conn.laddr.ip,
                    'type': 'tcp' if conn.type == 1 else 'udp'
                })

        # Store in database
        conn = get_db()
        c = conn.cursor()

        # Upsert server by hostname without deleting/recreating the row
        # (issue #4): INSERT OR REPLACE triggers ON DELETE CASCADE on services
        # and discovery_history and resets non-discovered server metadata.
        c.execute('''
            INSERT INTO servers
            (hostname, ip_address, os_type, os_version, cpu_cores, memory_gb, disk_gb, last_seen, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')
            ON CONFLICT(hostname) DO UPDATE SET
                ip_address = excluded.ip_address,
                os_type = excluded.os_type,
                os_version = excluded.os_version,
                cpu_cores = excluded.cpu_cores,
                memory_gb = excluded.memory_gb,
                disk_gb = excluded.disk_gb,
                last_seen = excluded.last_seen,
                status = excluded.status,
                updated_at = CURRENT_TIMESTAMP
        ''', (
            hostname, ip_address, system_info['os_type'],
            system_info['os_version'][:50] if system_info['os_version'] else 'Unknown',
            system_info['cpu_cores'], system_info['memory_gb'],
            system_info['disk_gb'], datetime.now()
        ))

        server_id = c.execute(
            'SELECT id FROM servers WHERE hostname = ?', (hostname,)
        ).fetchone()[0]

        # Store discovery data
        c.execute('''
            INSERT INTO discovery_history (server_id, discovery_type, data)
            VALUES (?, 'local_discovery', ?)
        ''', (server_id, json.dumps({
            'system': system_info,
            'services': services[:20],  # Top 20 services
            'connections': connections
        })))

        conn.commit()
        conn.close()

        return jsonify({
            'success': True,
            'data': {
                'system': system_info,
                'services_count': len(services),
                'connections_count': len(connections)
            }
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/server/add', methods=['POST'])
def add_server():
    """Add a new server"""
    data = request.json

    conn = get_db()
    c = conn.cursor()

    try:
        c.execute('''
            INSERT INTO servers
            (hostname, ip_address, os_type, os_version, environment, owner, notes, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            data['hostname'], data.get('ip_address'), data.get('os_type'),
            data.get('os_version'), data.get('environment', 'production'),
            data.get('owner'), data.get('notes'), 'active'
        ))

        conn.commit()
        server_id = c.lastrowid

        return jsonify({'success': True, 'server_id': server_id})

    except sqlite3.IntegrityError:
        return jsonify({'success': False, 'error': 'Server already exists'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/server/<int:server_id>', methods=['PUT'])
def update_server(server_id):
    """Update server information.

    Partial update (BR-109): only fields present in the request body are
    written; omitted fields keep their existing values.
    """
    data = request.json or {}

    conn = get_db()
    c = conn.cursor()

    try:
        allowed = ['hostname', 'ip_address', 'os_type', 'os_version',
                   'environment', 'status', 'owner', 'location', 'notes']
        updates = {field: data[field] for field in allowed if field in data}

        set_clause = ', '.join(
            [f'{field} = ?' for field in updates] + ['updated_at = CURRENT_TIMESTAMP']
        )
        c.execute(
            f'UPDATE servers SET {set_clause} WHERE id = ?',
            (*updates.values(), server_id)
        )

        conn.commit()

        if c.rowcount == 0:
            return jsonify({'success': False, 'error': 'Server not found'}), 404

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/server/<int:server_id>', methods=['DELETE'])
def delete_server(server_id):
    """Delete a server"""
    conn = get_db()
    c = conn.cursor()

    try:
        c.execute('DELETE FROM servers WHERE id = ?', (server_id,))
        conn.commit()

        if c.rowcount == 0:
            return jsonify({'success': False, 'error': 'Server not found'}), 404

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/application/add', methods=['POST'])
def add_application():
    """Add a new application"""
    data = request.json

    conn = get_db()
    c = conn.cursor()

    try:
        c.execute('''
            INSERT INTO applications
            (name, version, type, language, owner, criticality, notes,
             repository_url, documentation_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            data['name'], data.get('version'), data.get('type'),
            data.get('language'), data.get('owner'),
            data.get('criticality', 'medium'), data.get('notes'),
            data.get('repository_url'), data.get('documentation_url')
        ))

        conn.commit()
        app_id = c.lastrowid

        return jsonify({'success': True, 'application_id': app_id})

    except sqlite3.IntegrityError:
        return jsonify({'success': False, 'error': 'Application already exists'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/application/<int:app_id>', methods=['PUT'])
def update_application(app_id):
    """Update application information.

    Partial update (BR-109): only fields present in the request body are
    written; omitted fields keep their existing values.
    """
    data = request.json or {}

    conn = get_db()
    c = conn.cursor()

    try:
        allowed = ['name', 'version', 'type', 'language',
                   'criticality', 'owner', 'notes', 'repository_url', 'documentation_url']
        updates = {field: data[field] for field in allowed if field in data}

        set_clause = ', '.join(
            [f'{field} = ?' for field in updates] + ['updated_at = CURRENT_TIMESTAMP']
        )
        c.execute(
            f'UPDATE applications SET {set_clause} WHERE id = ?',
            (*updates.values(), app_id)
        )

        conn.commit()

        if c.rowcount == 0:
            return jsonify({'success': False, 'error': 'Application not found'}), 404

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/application/<int:app_id>', methods=['DELETE'])
def delete_application(app_id):
    """Delete an application"""
    conn = get_db()
    c = conn.cursor()

    try:
        c.execute('DELETE FROM applications WHERE id = ?', (app_id,))
        conn.commit()

        if c.rowcount == 0:
            return jsonify({'success': False, 'error': 'Application not found'}), 404

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/service/add', methods=['POST'])
def add_service():
    """Add a new service"""
    data = request.json

    conn = get_db()
    c = conn.cursor()

    try:
        c.execute('''
            INSERT INTO services
            (server_id, application_id, service_name, port, protocol, status)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (
            data['server_id'], data.get('application_id'),
            data['service_name'], data.get('port'),
            data.get('protocol', 'tcp'), data.get('status', 'running')
        ))

        conn.commit()
        service_id = c.lastrowid

        return jsonify({'success': True, 'service_id': service_id})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/service/<int:service_id>', methods=['PUT'])
def update_service(service_id):
    """Update service information.

    Partial update (BR-109): only fields present in the request body are
    written; omitted fields keep their existing values.
    """
    data = request.json or {}

    conn = get_db()
    c = conn.cursor()

    try:
        allowed = ['service_name', 'port', 'protocol', 'status',
                   'process_name', 'start_command', 'config_file', 'log_file']
        updates = {field: data[field] for field in allowed if field in data}

        set_clause = ', '.join(
            [f'{field} = ?' for field in updates] + ['updated_at = CURRENT_TIMESTAMP']
        )
        c.execute(
            f'UPDATE services SET {set_clause} WHERE id = ?',
            (*updates.values(), service_id)
        )

        conn.commit()

        if c.rowcount == 0:
            return jsonify({'success': False, 'error': 'Service not found'}), 404

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/service/<int:service_id>', methods=['DELETE'])
def delete_service(service_id):
    """Delete a service"""
    conn = get_db()
    c = conn.cursor()

    try:
        c.execute('DELETE FROM services WHERE id = ?', (service_id,))
        conn.commit()

        if c.rowcount == 0:
            return jsonify({'success': False, 'error': 'Service not found'}), 404

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/dependency/add', methods=['POST'])
def add_dependency():
    """Add a service dependency"""
    data = request.json

    conn = get_db()
    c = conn.cursor()

    try:
        c.execute('''
            INSERT INTO dependencies
            (source_service_id, target_service_id, dependency_type, description)
            VALUES (?, ?, ?, ?)
        ''', (
            data['source_service_id'], data['target_service_id'],
            data.get('dependency_type', 'requires'), data.get('description')
        ))

        conn.commit()

        return jsonify({'success': True})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/stats')
def api_stats():
    """Get CMDB statistics"""
    conn = get_db()
    c = conn.cursor()

    stats = {
        'servers': {
            'total': c.execute('SELECT COUNT(*) FROM servers').fetchone()[0],
            'active': c.execute("SELECT COUNT(*) FROM servers WHERE status='active'").fetchone()[0],
            'by_os': dict(c.execute('SELECT os_type, COUNT(*) FROM servers GROUP BY os_type').fetchall()),
            'by_env': dict(c.execute('SELECT environment, COUNT(*) FROM servers WHERE environment IS NOT NULL GROUP BY environment').fetchall())
        },
        'applications': {
            'total': c.execute('SELECT COUNT(*) FROM applications').fetchone()[0],
            'by_criticality': dict(c.execute('SELECT criticality, COUNT(*) FROM applications WHERE criticality IS NOT NULL GROUP BY criticality').fetchall())
        },
        'services': {
            'total': c.execute('SELECT COUNT(*) FROM services').fetchone()[0],
            'running': c.execute("SELECT COUNT(*) FROM services WHERE status='running'").fetchone()[0]
        },
        'dependencies': {
            'total': c.execute('SELECT COUNT(*) FROM dependencies').fetchone()[0]
        }
    }

    conn.close()

    return jsonify(stats)

@app.route('/api/discovery/history')
def discovery_history():
    """Get discovery history"""
    conn = get_db()
    c = conn.cursor()

    history = c.execute('''
        SELECT * FROM discovery_history
        ORDER BY discovered_at DESC
        LIMIT 20
    ''').fetchall()

    conn.close()

    return jsonify({
        'history': [dict(h) for h in history]
    })

@app.route('/api/export/<table>')
def export_table(table):
    """Export table data as CSV"""
    if table not in ['servers', 'applications', 'services', 'dependencies']:
        return jsonify({'error': 'Invalid table'}), 400

    conn = get_db()
    c = conn.cursor()

    rows = c.execute(f'SELECT * FROM {table}').fetchall()

    # Create CSV
    output = io.StringIO()
    if rows:
        writer = csv.writer(output)
        writer.writerow(rows[0].keys())  # Headers
        writer.writerows([list(row) for row in rows])

    conn.close()

    # Create response
    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode()),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'{table}_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.csv'
    )

@app.route('/api/import/<table>', methods=['POST'])
def import_table(table):
    """Import CSV data"""
    if table not in ['servers', 'applications']:
        return jsonify({'error': 'Invalid table'}), 400

    file = request.files.get('file')
    if not file:
        return jsonify({'error': 'No file provided'}), 400

    # Read CSV
    stream = io.StringIO(file.stream.read().decode("UTF8"), newline=None)
    csv_reader = csv.DictReader(stream)

    conn = get_db()
    c = conn.cursor()

    imported = 0
    errors = []

    for row in csv_reader:
        try:
            if table == 'servers':
                c.execute('''
                    INSERT OR IGNORE INTO servers
                    (hostname, ip_address, os_type, os_version, environment, owner)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (
                    row.get('hostname'), row.get('ip_address'),
                    row.get('os_type'), row.get('os_version'),
                    row.get('environment'), row.get('owner')
                ))
            elif table == 'applications':
                c.execute('''
                    INSERT OR IGNORE INTO applications
                    (name, version, type, language, owner)
                    VALUES (?, ?, ?, ?, ?)
                ''', (
                    row.get('name'), row.get('version'),
                    row.get('type'), row.get('language'), row.get('owner')
                ))

            if c.rowcount > 0:
                imported += 1

        except Exception as e:
            errors.append(f"Row error: {str(e)}")

    conn.commit()
    conn.close()

    return jsonify({
        'success': True,
        'imported': imported,
        'errors': errors
    })

# Schema creation runs at import, not only under __main__. Every statement is
# CREATE TABLE IF NOT EXISTS, so this is idempotent and cheap. It matters
# because any WSGI server (gunicorn, uwsgi) imports this module rather than
# executing it, and would previously have served every request against a
# database with no tables. Found by trying to run the contract suite.
init_db()


if __name__ == '__main__':

    port = int(os.environ.get('PORT', 5000))
    # Debug is opt-in via FLASK_DEBUG, never the default (RISK-102): the
    # Werkzeug debugger allows code execution from the browser. Bind to
    # loopback unless CMDB_HOST is set explicitly (e.g. 0.0.0.0 in Docker).
    debug = os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes', 'on')
    host = os.environ.get('CMDB_HOST', '127.0.0.1')
    app.run(host=host, port=port, debug=debug)