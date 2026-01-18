from aiohttp import web
import logging
import os

routes = web.RouteTableDef()

@routes.get('/')
async def health_check(request):
    """Simple health check for hosting platforms (Render, Fly, etc.)"""
    return web.Response(text="Zenit Watcher is running!")

@routes.get('/health')
async def health_check_json(request):
    return web.json_response({"status": "ok"})

async def start_server():
    """
    Start the background web server.
    Only starts if 'PORT' env var is set (Render/Fly/Heroku).
    Skips on local machine or PythonAnywhere (where port binding is restricted).
    """
    if "PORT" not in os.environ:
        logging.info("🚫 No PORT env var found. Web server disabled (running in standalone mode).")
        return

    app = web.Application()
    app.add_routes(routes)
    
    port = int(os.environ["PORT"])
    runner = web.AppRunner(app)
    await runner.setup()
    
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    
    logging.info(f"🕸 Web server started on port {port}")
