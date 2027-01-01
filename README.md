# KNG Smart Meter (Kärnten Netz) für Home Assistant

Inoffizielle Erweiterung. Sie meldet sich im KNG „Mein Portal“ (services.kaerntennetz.at) an
und holt alle paar Stunden die Viertelstundenwerte des Vortags für alle Strom-Anlagen des Kontos.

- Die Werte landen als Langzeit-Statistik `kng_smartmeter:verbrauch_<anlage>` in Home Assistant
  (für das Energie-Dashboard und die Karte „Statistik-Diagramm“).
- Die Leistung steht als Statistik `kng_smartmeter:leistung_<anlage>` bereit: pro Stunde Mittelwert sowie
  höchste und niedrigste Viertelstunde (die Viertelstundenspitze bleibt erhalten).
- Pro Anlage gibt es die Sensoren „Verbrauch letzter Tag“, „Spitzenleistung letzter Tag“ (mit Uhrzeit)
  und „Datenstand“.
- Einmalig werden alle älteren Werte nachgeladen, die das Portal anbietet: Viertelstunden über
  „Profil herunterladen“ (ein Abruf pro Monat) und davor Tageswerte (nur Verbrauch, keine Leistung).
  Klappt das nicht, gibt es eine Meldung und höchstens drei weitere Versuche.

Die Werte sind immer vom Vortag, nicht live. Ändert KNG das Portal, kann die Erweiterung ausfallen.

## Installation
Marketplace (HACS) → Benutzerdefiniertes Repository → dieses Repository, Typ „Integration“.
Danach Home Assistant neu starten und unter Einstellungen → Geräte & Dienste „KNG Smart Meter“ hinzufügen.
