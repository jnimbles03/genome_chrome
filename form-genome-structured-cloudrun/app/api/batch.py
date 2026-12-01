# app/api/batch.py
# RESTful API endpoints for batch processing

from flask import Blueprint, request, jsonify
from typing import Dict, Any, List
import logging

from app.services.storage import (
    add_batch, get_batch_status, get_recent_batches,
    get_queue_stats, init_db
)
from app.services.discovery_runner import (
    start_discovery, DiscoveryCapacityError, DISCOVERY_DEADLINE_SECONDS
)

logger = logging.getLogger(__name__)

# Create Blueprint
batch_bp = Blueprint('batch', __name__, url_prefix='/api/batch')

# Initialize database on import
# Database initialized in create_app

MAX_DISCOVERY_FORMS = 5000

# =============================================================================
# API Endpoints
# =============================================================================

@batch_bp.route('/create', methods=['POST'])
def create_batch():
    """
    Create a new batch of jobs.

    Request body (Option 1 - Direct PDF URLs):
    {
        "urls": ["https://example.com/form1.pdf", "https://example.com/form2.pdf"],
        "name": "Optional batch name",
        "config": {
            "priority": 0,
            "max_retries": 3
        }
    }

    Request body (Option 2 - Website Discovery):
    {
        "url": "https://example.com",
        "max_forms": 5000,
        "name": "Optional batch name"
    }

    Response:
    {
        "success": true,
        "batch_id": "batch_1234567890_abc123",
        "total_jobs": 100,
        "message": "Batch created successfully"
    }

    Website discovery answers 202 right away with a batch in 'discovering'
    state; poll /api/batch/status/<batch_id> for progress. It answers 429 when
    every discovery slot on this instance is busy.
    """
    try:
        # Parse request
        data = request.get_json()
        if not data:
            return jsonify({
                "success": False,
                "error": "Invalid JSON"
            }), 400

        # Check if this is a discovery request (single URL)
        if 'url' in data and 'urls' not in data:
            seed_url = data.get('url')
            seed_url = seed_url.strip() if isinstance(seed_url, str) else ''
            if not seed_url:
                return jsonify({
                    "success": False,
                    "error": "URL cannot be empty"
                }), 400

            try:
                max_forms = int(data.get('max_forms', MAX_DISCOVERY_FORMS))
            except (TypeError, ValueError):
                return jsonify({
                    "success": False,
                    "error": "max_forms must be an integer"
                }), 400
            max_forms = max(1, min(max_forms, MAX_DISCOVERY_FORMS))
            batch_name = data.get('name') or f"Scan of {seed_url}"

            try:
                batch_id = start_discovery(seed_url, max_forms, batch_name)
            except DiscoveryCapacityError:
                logger.warning(f"Discovery rejected for {seed_url}: all slots busy")
                response = jsonify({
                    "success": False,
                    "error": "Too many website scans in progress; try again shortly"
                })
                response.headers['Retry-After'] = str(DISCOVERY_DEADLINE_SECONDS)
                return response, 429

            logger.info(f"Queued hybrid discovery for batch {batch_id}: {seed_url} (max {max_forms} forms)")

            return jsonify({
                "success": True,
                "batch_id": batch_id,
                "total_jobs": 0,
                "status": "discovering",
                "message": "Website scan started; poll batch status for progress"
            }), 202

        # Original behavior: Direct PDF URLs
        urls = data.get('urls', [])
        if not urls:
            return jsonify({
                "success": False,
                "error": "No URLs provided"
            }), 400

        if not isinstance(urls, list):
            return jsonify({
                "success": False,
                "error": "URLs must be a list"
            }), 400

        # Filter valid URLs
        valid_urls = []
        for url in urls:
            if isinstance(url, str) and url.strip().lower().endswith('.pdf'):
                valid_urls.append(url.strip())

        if not valid_urls:
            return jsonify({
                "success": False,
                "error": "No valid PDF URLs provided"
            }), 400

        # Optional parameters
        batch_name = data.get('name')
        config = data.get('config', {})

        # Create batch
        batch_id = add_batch(
            urls=valid_urls,
            batch_name=batch_name,
            config=config
        )

        logger.info(f"Created batch {batch_id} with {len(valid_urls)} jobs")

        return jsonify({
            "success": True,
            "batch_id": batch_id,
            "total_jobs": len(valid_urls),
            "message": f"Batch created successfully with {len(valid_urls)} jobs"
        }), 201

    except Exception as e:
        logger.error(f"Batch creation failed: {str(e)}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@batch_bp.route('/status/<batch_id>', methods=['GET'])
def get_status(batch_id: str):
    """
    Get status of a batch.

    Response:
    {
        "success": true,
        "batch": {
            "batch_id": "batch_1234567890_abc123",
            "name": "My Batch",
            "total_jobs": 100,
            "completed_jobs": 75,
            "failed_jobs": 5,
            "status": "running",
            "progress": 80.0,
            "created_at": 1234567890,
            "completed_at": null,
            "job_breakdown": {
                "pending": 20,
                "processing": 5,
                "completed": 75,
                "failed": 5
            }
        }
    }
    """
    try:
        batch = get_batch_status(batch_id)

        if not batch:
            return jsonify({
                "success": False,
                "error": "Batch not found"
            }), 404

        return jsonify({
            "success": True,
            "batch": batch
        })

    except Exception as e:
        logger.error(f"Failed to get batch status: {str(e)}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@batch_bp.route('/list', methods=['GET'])
def list_batches():
    """
    List recent batches.

    Query parameters:
    - limit: Number of batches to return (default 10, max 100)

    Response:
    {
        "success": true,
        "batches": [
            {
                "batch_id": "batch_1234567890_abc123",
                "name": "My Batch",
                "total_jobs": 100,
                "completed_jobs": 100,
                "failed_jobs": 0,
                "status": "completed",
                "created_at": 1234567890,
                "completed_at": 1234567990
            },
            ...
        ],
        "count": 10
    }
    """
    try:
        # Parse limit parameter
        limit = request.args.get('limit', default=10, type=int)
        limit = max(1, min(limit, 100))  # Clamp between 1 and 100

        # Get batches
        batches = get_recent_batches(limit=limit)

        return jsonify({
            "success": True,
            "batches": batches,
            "count": len(batches)
        })

    except Exception as e:
        logger.error(f"Failed to list batches: {str(e)}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@batch_bp.route('/stats', methods=['GET'])
def get_stats():
    """
    Get overall queue statistics.

    Response:
    {
        "success": true,
        "stats": {
            "pending": 50,
            "processing": 5,
            "completed": 1000,
            "failed": 10,
            "total": 1065
        }
    }
    """
    try:
        stats = get_queue_stats()

        return jsonify({
            "success": True,
            "stats": stats
        })

    except Exception as e:
        logger.error(f"Failed to get stats: {str(e)}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@batch_bp.route('/health', methods=['GET'])
def health():
    """
    Health check endpoint.

    Response:
    {
        "success": true,
        "status": "healthy",
        "database": "connected"
    }
    """
    try:
        # Try to get stats to verify database connection
        get_queue_stats()

        return jsonify({
            "success": True,
            "status": "healthy",
            "database": "connected"
        })

    except Exception as e:
        logger.error(f"Health check failed: {str(e)}")
        return jsonify({
            "success": False,
            "status": "unhealthy",
            "error": str(e)
        }), 500


# =============================================================================
# Error Handlers
# =============================================================================

@batch_bp.errorhandler(404)
def not_found(e):
    """Handle 404 errors"""
    return jsonify({
        "success": False,
        "error": "Endpoint not found"
    }), 404


@batch_bp.errorhandler(405)
def method_not_allowed(e):
    """Handle 405 errors"""
    return jsonify({
        "success": False,
        "error": "Method not allowed"
    }), 405


@batch_bp.errorhandler(500)
def internal_error(e):
    """Handle 500 errors"""
    logger.error(f"Internal error: {str(e)}")
    return jsonify({
        "success": False,
        "error": "Internal server error"
    }), 500


# =============================================================================
# Blueprint Registration Helper
# =============================================================================

def register_batch_api(app):
    """
    Register batch API blueprint with Flask app.

    Usage:
        from flask import Flask
        from app.api.batch import register_batch_api

        app = Flask(__name__)
        register_batch_api(app)
    """
    app.register_blueprint(batch_bp)
    logger.info("Batch API registered")
