import hashlib
import sqlite3
import tempfile
from pathlib import Path

from iphone_merge import ContactStore, extract_contacts
from iphone_merge import extract_vcard_contacts


with tempfile.TemporaryDirectory() as td:
    backup = Path(td) / "backup"
    backup.mkdir()
    address = Path(td) / "address.db"
    con = sqlite3.connect(address)
    con.executescript("""
        CREATE TABLE ABPerson (First TEXT, Last TEXT, Middle TEXT, Organization TEXT);
        CREATE TABLE ABMultiValue (record_id INTEGER, property INTEGER, label INTEGER, value TEXT);
        CREATE TABLE ABMultiValueLabel (value TEXT);
        INSERT INTO ABMultiValueLabel(value) VALUES ('_$!<Mobile>!$_'), ('_$!<Home>!$_');
        INSERT INTO ABPerson(First, Last, Middle, Organization) VALUES ('Анна', 'Иванова', '', '');
        INSERT INTO ABMultiValue(record_id, property, label, value) VALUES
          (1, 3, 1, '+7 701 123-45-67'),
          (1, 4, 2, 'anna@example.com');
    """)
    con.commit()
    con.close()
    file_id = hashlib.sha1(b"contact-fixture").hexdigest()
    stored = backup / file_id[:2] / file_id
    stored.parent.mkdir()
    stored.write_bytes(address.read_bytes())
    manifest = sqlite3.connect(backup / "Manifest.db")
    manifest.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT)")
    manifest.execute(
        "INSERT INTO Files VALUES (?, 'HomeDomain', 'Library/AddressBook/AddressBook.sqlitedb')",
        (file_id,),
    )
    manifest.commit()
    manifest.close()
    contacts = extract_contacts(backup)
    assert len(contacts) == 1
    assert contacts[0].display_name == "Анна Иванова"
    assert contacts[0].phones[0][1] == "+7 701 123-45-67"
    store = ContactStore()
    store.add_many(contacts)
    store.add_many(contacts)
    assert len(store.contacts) == 1 and len(store.duplicates) == 1
    output = Path(td) / "output"
    store.export(output)
    vcf = (output / "contacts.vcf").read_text(encoding="utf-8")
    assert "Анна Иванова" in vcf and "+7 701 123-45-67" in vcf
    parsed = extract_vcard_contacts(output / "contacts.vcf")
    assert len(parsed) == 1
    assert parsed[0].display_name == "Анна Иванова"
    print("contact fixture: ok")
