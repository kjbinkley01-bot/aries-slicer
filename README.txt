Aries Link - print from Aries Slice to your Voxelab Aries over Wi-Fi
====================================================================

Browsers can't talk to the Aries directly (it only takes a raw network
connection, the kind VoxelMaker uses), so this small helper runs on your
computer and passes prints along. You still use the slicer in your browser.

First time
  1. Install Python 3 from https://www.python.org/downloads/
     (on the first installer screen, tick "Add python.exe to PATH").
  2. On the Aries, join your Wi-Fi and note the IP address on its Info screen.

Every time
  1. Double-click "Start Aries Link.bat". Your browser opens Aries Slice.
  2. In the "Print over Wi-Fi" panel, click Find printer (or type the IP).
  3. Slice, then click "Send and print". Keep the black window open until
     the upload finishes; the print itself doesn't need it.

Printer diagnostics
  Click "Printer" at the top of the slicer for live temperature charts,
  heater/bed/fan health tests, leveling help, print history and upkeep
  reminders. Aries Link checks on the printer every few seconds while the
  page is open or a print is running. History and test results are saved in
  the "data" folder next to aries_link.py.

Phones and tablets
  Use "Start Aries Link (phones too).bat" instead and open the address it
  prints on your phone. Windows may ask to allow Python through the firewall;
  allow it on private networks only.

Notes
  - Close VoxelMaker first: the printer takes one connection at a time.
    Close the Aries Slice tab too if you want to use VoxelMaker.
  - The Aries doesn't support WPA3-only Wi-Fi; use WPA2 if it won't join.
  - Uploads over the Aries' Wi-Fi can be slow, so a large print may take
    a few minutes to send.
  - Files go to the printer's internal storage (0:/user/); you can print
    them again later from the printer's menu.
  - The helper only accepts requests from the Aries Slice page it serves
    and only talks to addresses on your own network.
