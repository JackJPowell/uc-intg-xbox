# Azure App Registration and OAuth Setup

Follow the [configuration instructions in the README](README.md#configuration)
for Azure app registration and integration setup.

Register this exact redirect URI in your Azure app:

```text
https://connect.unfurled.link/oauth/callback
```

Existing installations using a localhost redirect must add this URI before
signing in again. The integration now uses the ucapi-framework OAuth relay.
Open the authorization link, complete sign-in and the relay instructions, then
return to setup and click **Next**. Use **Restart sign-in** if authorization fails
or expires.

The browser must reach the integration host on TCP port **10999**. The integration
needs outbound HTTPS access to the relay. Docker Compose publishes port 10999.
