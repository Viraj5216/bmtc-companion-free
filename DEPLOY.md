# Free deployment copy

This folder is separate from the original project. The database snapshot is
compressed into GitHub-sized parts and restored during the Docker build.
Render Blueprint requests the Free plan. Review the plan in the dashboard
before applying it. Free instances sleep and have resource limits.

Publish this folder to a new private GitHub repository, connect it to Render
and deploy the Blueprint. Do not add .env or credentials to Git. To enable
Gemini, set GEMINI_API_KEY as a secret in the Render dashboard only after
checking your Google API free quota and billing settings. Without it the
app uses deterministic fallback. Test memory, journeys, live feed access,
and AI on the hosted URL before sharing. Free hosting cannot guarantee uptime.
