import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.environ["BOT_TOKEN"]
ADMIN_TG_ID: int = int(os.environ["ADMIN_TG_ID"])
SPREADSHEET_ID: str = os.environ["SPREADSHEET_ID"]
CREDENTIALS_FILE: str = os.getenv("CREDENTIALS_FILE", "credentials.json")
