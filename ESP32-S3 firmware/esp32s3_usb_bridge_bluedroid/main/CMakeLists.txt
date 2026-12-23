idf_component_register(SRCS "main.c"
                    INCLUDE_DIRS "."
                    REQUIRES esp_tinyusb nvs_flash bt)

# Shorter radio time reservation per link, and interval changes with two or three links
# (see PLAN_SLOTS in main.c).
if(IDF_VERSION_MAJOR EQUAL 5)
    target_link_options(${COMPONENT_LIB} INTERFACE
                        "-Wl,--wrap=r_sch_plan_req" "-Wl,--wrap=r_sch_plan_set_hack"
                        "-Wl,--wrap=hci_le_con_upd_cmd_pre_handler")
endif()
