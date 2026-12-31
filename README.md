# KNG Smart Meter (Kärnten Netz) für Home Assistant

Inoffizielle Erweiterung. Sie meldet sich im KNG „Mein Portal“ (services.kaerntennetz.at) an
und holt alle paar Stunden die Viertelstundenwerte des Vortags für alle Strom-Anlagen des Kontos.

- Die Werte landen als Langzeit-Statistik `kng_smartmeter:verbrauch_<anlage>` in Home Assistant
  (für das Energie-Dashboard und die Karte „Statistik-Diagramm“).
- Pro Anlage gibt es die Sensoren „Verbrauch letzter Tag“, „Spitzenleistung letzter Tag“ und „Datenstand“.
- Beim ersten Start werden die letzten 14 Tage nachgeladen.

Die Werte sind immer vom Vortag, nicht live. Ändert KNG das Portal, kann die Erweiterung ausfallen.

## Installation
Marketplace (HACS) → Benutzerdefiniertes Repository → dieses Repository, Typ „Integration“.
Danach Home Assistant neu starten und unter Einstellungen → Geräte & Dienste „KNG Smart Meter“ hinzufügen.
