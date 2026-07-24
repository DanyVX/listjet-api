import csv
import dedupe
import sys

def seed_database(csv_path):
    print(f"\n🚀 Reading {csv_path} and injecting live listings into the database...")
    
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            
            inserted = 0
            for row in reader:
                # Grab the IDs from the C.P.W columns
                seller_id = row.get("Seller Item ID", "").strip()
                ebay_num  = row.get("eBay Item #", "").strip()
                status    = row.get("STATUS", "").strip().upper()

                # Only inject items that actually have a Seller ID
                if seller_id:
                    # 1. Add it to the database so the scraper skips it
                    dedupe.mark_seen(seller_id, meta={
                        "sku": row.get("SKU", ""),
                        "title": row.get("ITEM TITLE", "")
                    })
                    
                    # 2. If it's live on eBay, attach the eBay Item Number
                    if ebay_num and status == "ACTIVE":
                        dedupe.add_ebay_item_num(seller_id, ebay_num)
                        
                    inserted += 1

        # mark_seen() batches writes in memory — nothing is actually saved
        # to the registry until flushed. There's no natural per-run end
        # point in this script the way main.py has, so flush explicitly.
        dedupe.flush_all()
        print(f"✅ Successfully injected {inserted} existing listings into the dedupe registry!")
        print("🛡️ Your bot is now fully protected against duplicating these items.\n")

    except FileNotFoundError:
        print(f"❌ Error: Could not find {csv_path}. Make sure the file is in the same folder.")

if __name__ == "__main__":
    seed_database("active_listings.csv")