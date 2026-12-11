# Callback service deploy (Render)
1. Put these files in a GitHub repo: app.py, requirements.txt, render.yaml
2. render.com -> New -> Blueprint -> pick the repo.
3. Set env vars: ADMIN_PASSWORD (pick one), TWILIO_SID, TWILIO_TOKEN,
   BASE_URL (your https://....onrender.com address).
4. Twilio console -> your number -> Voice: "Status callback" ->
   https://YOUR-URL/twilio/voice/<business-slug> (POST). Messaging webhook ->
   https://YOUR-URL/twilio/sms/<business-slug>.
Note: free Render disk is temporary (/tmp), so data resets on redeploys.
Use a paid disk or Postgres once you have paying clients.
