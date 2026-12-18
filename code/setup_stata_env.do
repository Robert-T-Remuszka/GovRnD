* setup_stata_env.do ----------------------------------------------------------
*
* Install the Stata packages this project needs.
*
*
* Everything installs with ", replace", so re-running is safe and simply
* refreshes each package.
*

* -----------------------------------------------------------------------------

version 12
set more off

* pystata needs 17+, and did_multiplegt_dyn needs 12+. The binding constraint is
* really the Python side, so fail loudly here rather than halfway through a build.
if c(stata_version) < 17 {
    di as error "Stata " c(stata_version) " is too old: pystata needs 17 or newer."
    exit 9
}

* gtools FIRST. did_multiplegt_dyn calls into it and refuses to run without it,
* but installing the estimator alone gives no error -- it fails later, at the
* point of estimation, with a message that reads like a warning.
ssc install gtools, replace

* The estimator itself: de Chaisemartin & D'Haultfoeuille's intertemporal
* treatment effects command, which is what the design in notes/DiD.md is built
* on. Not did_multiplegt, which is the older 2020 AER command.
ssc install did_multiplegt_dyn, replace

* LaTeX tables straight out of Stata.
ssc install estout, replace

* For the two-way fixed effects event study the notes keep as a contrast to the
* DID_{g,l} estimates. ftools is reghdfe's dependency.
ssc install ftools, replace
ssc install reghdfe, replace

* Report what actually landed, so a log of this run records the versions.
di _n "{hline 78}"
di "Installed package versions on " c(current_date)
di "{hline 78}"
* "cap noi", not "cap": plain cap would swallow the version lines this block
* exists to print, leaving a log that proves nothing.
foreach p in gtools did_multiplegt_dyn estout esttab ftools reghdfe {
    cap noi which `p'
    if _rc di as error "FAILED TO INSTALL: `p'"
}

* gtools ships compiled plugins, one per platform. Calling gegen actually loads
* the plugin, which checking for the ado files would not: a wrong-platform or
* missing .plugin passes every file check and then fails at the first real use.
clear
set obs 10
gen byte x = 1
cap noi gegen double xt = total(x)
if _rc {
    di as error "gtools installed but its plugin will not load on this platform"
}
else di _n "gtools plugin loads: gegen returned " xt[1] " (expected 10)"

di _n "setup_stata_env.do finished with rc=" _rc
