
import os
from datetime import datetime

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

credentials = Credentials.from_service_account_file(
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"],
    scopes=["https://www.googleapis.com/auth/spreadsheets"]
)

service = build("sheets", "v4", credentials=credentials)

result = service.spreadsheets().values().append(
    spreadsheetId=os.environ["GOOGLE_SHEET_ID"],
    range="KiemThu!A:B",
    valueInputOption="RAW",
    insertDataOption="INSERT_ROWS",
    body={
        "values": [[
            "ESP32-C3 TEST",
            datetime.now().isoformat()
        ]]
    }
).execute()

print("Google Sheets connection OK!")
print(result["updates"]["updatedRange"])

