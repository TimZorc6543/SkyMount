<h1 align="center">SkyMount</h1>

<p align="center">Automated Celestial Object Locating and Tracking System</p>

<p align="center">
  <a href="Photos/16_9_26_M31.png">
    <img src="Photos/M31-preview.jpg" alt="Andromeda Galaxy (M31) photographed with SkyMount" width="850">
  </a>
  <br>
  <em>Andromeda Galaxy (M31) — captured using SkyMount, Askar 60F and Sony α6700.</em>
</p>

## 1. Project Overview

SkyMount is a homemade automated sky object location and tracking system. It is a redesigned standard German equatorial mount with added stepper motors and electrical components. It is designed to be used with an astrophotography telescope and camera to capture deep-sky images of objects like nebulae and galaxies.

## 2. Features

The main feature of SkyMount is automated sky object tracking. It also includes a large database of celestial objects, and it can use this database to move to any desired object and accurately track it. Other features include sky object position locating and slewing, a clear and usable GUI, emergency stop, error locating, and more.

## 3. System Architecture

Before use, the stand needs to be manually set up and polar aligned. After the manual setup, a GUI is used to control all the functions of the stand. The onboard microcontroller creates a local Wi-Fi network which can be used for wireless control. After the connection is made, the user sets the stand's home position, calibrates its exact position and settings, and selects the desired celestial object from the database. After that, the stand moves to that object, where it can begin tracking. After a desired amount of tracking time, the stand ends tracking and can be returned to its home position.

## More Information

- [Electrical components](Electronics/SkyMount_electrical_components.txt)
- [Detailed architecture](Documentation/Architecture.txt)
